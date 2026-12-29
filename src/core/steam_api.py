import logging
import requests
import json
import os
import tempfile
import re
import time
import socket
import select
import threading
import queue
from typing import Optional, Dict, List, Tuple, Callable

from utils.image_fetcher import ImageFetcher
from managers.db_manager import DatabaseManager
from core.omega_query import omega_pics

logger = logging.getLogger(__name__)


def _positive_size_raw(value):
    """Return ``value`` unchanged when it parses to int > 0, else None.

    Steam sends sizes as str/int mixed and uses "0" for unknown/placeholder
    depots; "0" is truthy, so truthiness fallbacks never fire for it.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        logger.debug("[SteamAPI] Unparseable size value %r (%s); treating as missing.", value, exc)
        return None
    return value if parsed > 0 else None


def _redact(text, proxy_url=None) -> str:
    """Credential-safe rendering of transport errors for logs/returns."""
    try:
        from utils.kuroko.redact import redact_proxy_text

        return redact_proxy_text(text, proxy_url=proxy_url)
    except Exception:
        return str(text)


def _proxies_for(proxy_url):
    """Per-request ``proxies=`` mapping, or None for the legacy direct path.

    The route is normalized here (the same gate every entrypoint already
    runs) so no caller can hand ``requests`` a raw ``socks5://`` URL -
    which would resolve the target hostname locally - or a malformed
    route that silently degrades. Idempotent for the already-normalized
    routes every current call site passes; malformed values raise
    ValueError (fixed-reason, credential-safe messages) instead of
    falling back to a direct connection.
    """
    clean = _normalize_route(proxy_url, False, "request")
    return {"http": clean, "https": clean} if clean else None


def _normalize_route(proxy_url=None, require_proxy: bool = False, what: str = "request"):
    """Normalize+validate an explicit proxy route (see utils.kuroko.redact).

    Raises RuntimeError/ValueError with credential-safe messages; callers
    convert to their own failure shape. Runs before any branch, cache use
    or network access so blank/whitespace/malformed routes can never
    degrade to a silent direct connection.
    """
    from utils.kuroko.redact import normalize_proxy_route

    return normalize_proxy_route(proxy_url, require_proxy=require_proxy, what=what)


def _proxy_kwargs(proxy_url=None, require_proxy: bool = False) -> dict:
    """Proxy kwargs for internal calls, empty unless a route was requested.

    Keeps default-path call shapes identical (internal collaborators and
    their test doubles never see kwargs they did not need before).
    """
    if proxy_url or require_proxy:
        return {"proxy_url": proxy_url, "require_proxy": require_proxy}
    return {}


def _proxy_refusal(what: str) -> str:
    """Actionable fail-closed message for require_proxy without a proxy_url."""
    return (
        f"Refusing unproxied {what}: require_proxy is set but no explicit "
        "proxy_url was supplied. Supply the job's proxy_url or disable "
        "require_proxy; no direct network access was attempted."
    )

try:
    import gevent.timeout
    GeventTimeout = gevent.timeout.Timeout
except Exception:
    GeventTimeout = ()

# Timeout types that poison a PICS job on the shared client, and the worker
# entrypoints whose timeout marks that client for a rebuild before reuse.
_TIMEOUT_TYPES = (TimeoutError,) + ((GeventTimeout,) if isinstance(GeventTimeout, type) else ())
_RECONNECT_TIMEOUT_FUNCS = frozenset({"_assella_raw_pics", "get_product_info"})

# Exponential backoff config for batched requests
BACKOFF_BASE = 1.0
BACKOFF_MAX = 30.0
BACKOFF_MULTIPLIER = 2.0
_batched_consecutive_failures = 0
_batched_failure_lock = threading.Lock()

def _import_steam_client():
    try:
        from steam.client import SteamClient as _SteamClient
        return _SteamClient
    except ImportError as err:
        if getattr(err, "name", None) == "eventemitter":
            from utils.eventemitter_compat import ensure_eventemitter
            if ensure_eventemitter():
                from steam.client import SteamClient as _SteamClient
                return _SteamClient
        raise


try:
    SteamClient = _import_steam_client()
    # Upstream steam-py bug workaround: Cryptodome raises ValueError on truncated/unpadded packets,
    # but cm.py _recv_messages only catches RuntimeError. Wrap ValueError into RuntimeError
    # so gevent greenlets disconnect cleanly on network drops without dumping raw tracebacks.
    try:
        import steam.core.crypto as steam_crypto
        _orig_sym_decrypt_hmac = steam_crypto.symmetric_decrypt_HMAC

        def _safe_symmetric_decrypt_HMAC(cyphertext, key, hmac_secret):
            try:
                return _orig_sym_decrypt_hmac(cyphertext, key, hmac_secret)
            except ValueError as val_err:
                raise RuntimeError(f"Unable to decrypt message (truncated block): {val_err}") from val_err

        steam_crypto.symmetric_decrypt_HMAC = _safe_symmetric_decrypt_HMAC
    except Exception:
        pass

    # TCP connection timeout patch: steam-py's TCPConnection._connect uses an un-timed socket.connect(),
    # causing gevent to block indefinitely (up to 127s) if a CM IP drops SYN packets or is dead.
    # We apply a 4.0s connect timeout so unresponsive CM servers fail fast and allow CMClient to try the next server.
    try:
        import steam.core.connection as steam_conn
        _orig_tcp_connect = steam_conn.TCPConnection._connect

        def _safe_tcp_connect(self, server_addr):
            self.socket.settimeout(4.0)
            try:
                _orig_tcp_connect(self, server_addr)
            finally:
                try:
                    self.socket.settimeout(None)
                except Exception:
                    pass

        steam_conn.TCPConnection._connect = _safe_tcp_connect
    except Exception as tcp_patch_err:
        logger.debug(f"Could not patch TCPConnection._connect: {tcp_patch_err}")
except ImportError as _steam_client_import_error:
    # Surface the real failure: this fires for a missing dependency of
    # steam[client] (e.g. eventemitter) exactly as for a missing package,
    # and the two look identical otherwise. Live PICS needs the supported
    # runtime (requirements.txt is locked for Python 3.13); an unsupported
    # interpreter may have steam installed without its client extras.
    SteamClient = None
    logger.warning(
        "`steam[client]` unavailable (%s). Skipping steam.client fetch method; "
        "live Steam PICS is disabled in this environment.",
        _steam_client_import_error,
    )


class _SteamClientWorker(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="SteamClientWorker")
        self.q = queue.Queue()
        self.client = None
        self._started_evt = threading.Event()
        self._needs_reconnect = False

    def _is_alive(self) -> bool:
        """Checks whether the client is connected and the underlying socket has not been closed remotely."""
        if not self.client or not getattr(self.client, "connected", False) or not getattr(self.client, "logged_on", False):
            return False
        conn = getattr(self.client, "connection", None)
        sock = getattr(conn, "socket", None)
        if sock is None:
            return False
        try:
            r, _, _ = select.select([sock], [], [], 0)
            if r:
                peek = sock.recv(1, socket.MSG_PEEK)
                if not peek:
                    return False
        except Exception:
            return False
        return True

    def _setup_client(self):
        """Initializes a fresh SteamClient and attaches immediate abort on disconnect."""
        if self.client:
            try:
                self.client.disconnect()
            except Exception as e:
                logger.debug(f"[SteamAPI] Ignoring disconnect error while resetting client: {e}")
        self.client = SteamClient()

        def _on_disconnect(*args):
            # Abort any waiting EventEmitter listeners immediately so wait_event does not hang
            callbacks = getattr(self.client, "_EventEmitter__callbacks", {})
            for ev in list(callbacks.keys()):
                for listener in list(callbacks[ev].keys()):
                    if hasattr(listener, "set_exception"):
                        try:
                            listener.set_exception(ConnectionError("Steam connection closed"))
                        except Exception:
                            pass

        self.client.on("disconnected", _on_disconnect)

    def _connect_and_login(self, max_retries: int = 2, timeout: int = 8) -> bool:
        """Connects and anonymously logs into Valve CM servers."""
        self._setup_client()
        try:
            connected = self.client.connect(retry=max_retries)
            if connected and getattr(self.client, "connected", False):
                self.client.anonymous_login()
                # SteamClient.anonymous_login() waits internally for ClientLogOnResponse
                # and fires 'logged_on' before returning; only wait if not yet logged_on.
                if getattr(self.client, "logged_on", False):
                    logger.debug("SteamClientWorker connected & logged on anonymously.")
                    return True
                login_ok = self.client.wait_event("logged_on", timeout=timeout)
                if login_ok is not None or getattr(self.client, "logged_on", False):
                    logger.debug("SteamClientWorker connected & logged on anonymously.")
                    return True
                else:
                    logger.warning("SteamClientWorker: timed out waiting for logged_on")
            else:
                logger.warning("SteamClientWorker: failed to connect to Valve CM servers.")
        except Exception as e:
            logger.error(f"SteamClientWorker connect error: {e}")
        return False

    def run(self):
        if not SteamClient:
            self._started_evt.set()
            return
        try:
            logger.debug("SteamClientWorker starting & initializing SteamClient...")
            self._connect_and_login(max_retries=3, timeout=10)
        finally:
            self._started_evt.set()

        while True:
            item = self.q.get()
            if item is None:
                break
            func_name, args, kwargs, reply_q = item
            try:
                if getattr(self, "_needs_reconnect", False):
                    # Deferred reconnect: a timed-out PICS job can poison the old client, so rebuild it before the next dispatch instead of mid-reply.
                    self._needs_reconnect = False
                    logger.info("SteamClientWorker: reconnecting before next query after PICS timeout...")
                    if not self._connect_and_login(max_retries=2, timeout=8):
                        reply_q.put((False, ConnectionError("SteamClient reconnect failed; skipping query")))
                        continue
                elif not self._is_alive():
                    logger.info("SteamClientWorker: connection closed or idle, reconnecting...")
                    if not self._connect_and_login(max_retries=2, timeout=8):
                        reply_q.put((False, ConnectionError("SteamClient reconnect failed; skipping query")))
                        continue

                # Run query with automatic single retry on mid-query disconnect
                try:
                    res = getattr(self.client, func_name)(*args, **kwargs)
                except (Exception, GeventTimeout) as call_err:
                    if func_name in _RECONNECT_TIMEOUT_FUNCS and isinstance(call_err, _TIMEOUT_TYPES):
                        self._needs_reconnect = True
                    if not self._is_alive():
                        logger.warning(
                            f"SteamClientWorker disconnected during {func_name} ({call_err}), reconnecting to retry..."
                        )
                        if self._connect_and_login(max_retries=2, timeout=8):
                            logger.info(f"SteamClientWorker reconnected, retrying {func_name}...")
                            res = getattr(self.client, func_name)(*args, **kwargs)
                            self._needs_reconnect = False
                        else:
                            raise call_err
                    else:
                        raise call_err

                reply_q.put((True, res))
            except (Exception, GeventTimeout) as e:
                if func_name in _RECONNECT_TIMEOUT_FUNCS and isinstance(e, _TIMEOUT_TYPES):
                    self._needs_reconnect = True
                logger.error(f"SteamClientWorker task error ({func_name}): {e}")
                reply_q.put((False, e))
            finally:
                self.q.task_done()

    def execute(self, func_name, *args, timeout=15, **kwargs):
        if not SteamClient:
            # No client library in this environment: fail fast and clearly
            # instead of spawning a worker thread that exits immediately
            # ("thread is dead") on every call.
            raise ConnectionError(
                "steam[client] unavailable; live Steam PICS disabled in this environment"
            )
        # Initial connect + anonymous login can try several CM servers and
        # wait on logon; never time out while it is still legitimately running.
        if not self._started_evt.wait(timeout=STEAM_WORKER_STARTUP_TIMEOUT):
            raise TimeoutError("SteamClientWorker startup timed out")
        if not self.is_alive():
            raise ConnectionError("SteamClientWorker thread is dead")

        reply_q = queue.Queue()
        self.q.put((func_name, args, kwargs, reply_q))
        try:
            ok, res = reply_q.get(timeout=timeout)
            if not ok:
                raise res
            return res
        except queue.Empty:
            raise TimeoutError(f"SteamClientWorker query '{func_name}' timed out after {timeout}s")


# First connect + anonymous login can span up to 4 CM attempts (~9s each
# with the 4s TCP timeout and retry spacing) plus the channel/logon waits
# (10s + 30s). Callers waiting for initial readiness must cover that budget
# instead of giving up mid-login.
STEAM_WORKER_STARTUP_TIMEOUT = 60

_steam_worker_instance = None
_steam_worker_lock = threading.Lock()


def get_steam_worker() -> _SteamClientWorker:
    global _steam_worker_instance
    with _steam_worker_lock:
        if _steam_worker_instance is None:
            _steam_worker_instance = _SteamClientWorker()
            if SteamClient:
                _steam_worker_instance.start()
            # Without a client library there is no thread to (re)spawn:
            # run() would exit immediately, so keep one inert instance
            # instead of churning a doomed thread per call. execute()
            # raises a clear unavailable error for such an instance.
        elif SteamClient and not _steam_worker_instance.is_alive():
            _steam_worker_instance = _SteamClientWorker()
            _steam_worker_instance.start()
        return _steam_worker_instance


def get_shared_client():
    worker = get_steam_worker()
    return worker.client


def disconnect_shared_client():
    """Intentionally a no-op.

    The shared anonymous Steam client is kept alive between jobs: tearing it
    down would force a reconnect (slow) on the next check, and issuing a
    disconnect through the worker's command queue can race its own reconnect
    logic. Kept as a named hook so call sites remain explicit.
    """
    return


CACHE_DIR = os.path.join(tempfile.gettempdir(), "mistwalker_api_cache")
CACHE_EXPIRATION_SECONDS = 86400

# SteamCMD is a single third-party host. When it stops answering, every caller
# pays two 5s connect timeouts per AppID - a full AT0-M scan spends most of its
# time waiting on a host that is not going to answer. After a few consecutive
# connection failures requests are paused for a few minutes so update checks
# finish at their own speed.
_STEAMCMD_BREAKER_LOCK = threading.Lock()
_STEAMCMD_FAILURE_STREAK = 0
_STEAMCMD_DOWN_UNTIL = 0.0
STEAMCMD_BREAKER_THRESHOLD = 3
STEAMCMD_BREAKER_SECONDS = 300


def _steamcmd_breaker_open() -> bool:
    with _STEAMCMD_BREAKER_LOCK:
        return time.time() < _STEAMCMD_DOWN_UNTIL


def steamcmd_requests_paused() -> bool:
    """True while connection failures have paused SteamCMD requests.

    Callers use this to tell "Steam says this AppID has no depots" apart from
    "Steam could not be asked": only the first is worth remembering.
    """
    return _steamcmd_breaker_open()


def _steamcmd_note_failure(err: object) -> None:
    global _STEAMCMD_FAILURE_STREAK, _STEAMCMD_DOWN_UNTIL
    with _STEAMCMD_BREAKER_LOCK:
        _STEAMCMD_FAILURE_STREAK += 1
        if _STEAMCMD_FAILURE_STREAK < STEAMCMD_BREAKER_THRESHOLD:
            return
        if time.time() < _STEAMCMD_DOWN_UNTIL:
            return
        _STEAMCMD_DOWN_UNTIL = time.time() + STEAMCMD_BREAKER_SECONDS
        _STEAMCMD_FAILURE_STREAK = 0
        logger.warning(
            f"SteamCMD API is unreachable ({_redact(err)}); pausing requests for "
            f"{STEAMCMD_BREAKER_SECONDS // 60} min so checks are not held up by connect timeouts."
        )


def _steamcmd_note_success() -> None:
    global _STEAMCMD_FAILURE_STREAK, _STEAMCMD_DOWN_UNTIL
    with _STEAMCMD_BREAKER_LOCK:
        _STEAMCMD_FAILURE_STREAK = 0
        _STEAMCMD_DOWN_UNTIL = 0.0


import concurrent.futures

def fetch_steamcmd_info(
    app_id: str,
    include_header: bool = True,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> dict:
    """
    Fetch app metadata directly from SteamCMD REST API (https://api.steamcmd.net/v1/info/:id).
    Fast, stateless HTTP request with no socket or gevent overhead.
    Returns standard app info dict or {} on failure.

    ``proxy_url`` routes this call (and only this call) through that proxy;
    with ``require_proxy=True`` and no ``proxy_url`` the call fails closed
    before any network access and returns {} — it never goes direct.
    Defaults preserve the legacy route exactly. This HTTP API is the
    proxy-capable fallback used instead of live Steam CM/PICS, whose shared
    anonymous client cannot be routed per-request safely.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "SteamCMD metadata request")
    except Exception as e:
        logger.warning(f"SteamCMD info for AppID {app_id}: {_redact(e)}")
        return {}
    # Circuit-breaker isolation: an explicit route neither reads nor writes
    # the shared legacy breaker, so failures against one bad proxy can
    # never disable unrelated healthy proxies or the direct path.
    explicit_route = proxy_url is not None
    appid_str = str(app_id)
    url = f"https://api.steamcmd.net/v1/info/{appid_str}"
    max_retries = 2
    if not explicit_route and _steamcmd_breaker_open():
        logger.debug(f"SteamCMD API paused after connection failures; skipping AppID {appid_str}")
        return {}
    for attempt in range(max_retries):
        try:
            res = requests.get(url, timeout=5, proxies=_proxies_for(proxy_url))
            if not explicit_route:
                _steamcmd_note_success()
            if res.status_code == 200:
                payload = res.json()
                if payload.get("status") == "success":
                    app_data = payload.get("data", {}).get(appid_str, {})
                    if app_data and isinstance(app_data, dict):
                        depots_raw = app_data.get("depots", {}) if isinstance(app_data.get("depots"), dict) else {}
                        branches_raw = depots_raw.get("branches", {}) if isinstance(depots_raw.get("branches"), dict) else {}

                        depot_info = {}
                        for depot_id, depot_data in depots_raw.items():
                            if not str(depot_id).isdigit() or not isinstance(depot_data, dict):
                                continue
                            config = depot_data.get("config", {})
                            manifests = depot_data.get("manifests", {})
                            manifest_public = manifests.get("public", {})
                            manifest_id = (
                                manifest_public.get("gid")
                                if isinstance(manifest_public, dict)
                                else manifest_public
                            )
                            depot_size = None
                            if isinstance(manifest_public, dict) and (manifest_public.get("size") or manifest_public.get("download")):
                                depot_size = manifest_public.get("size") or manifest_public.get("download")
                            elif depot_data.get("maxsize"):
                                depot_size = depot_data["maxsize"]

                            dlc_appid = depot_data.get("dlcappid")
                            depot_info[str(depot_id)] = {
                                "name": depot_data.get("name"),
                                "oslist": config.get("oslist"),
                                "osarch": config.get("osarch") or depot_data.get("osarch"),
                                "language": config.get("language"),
                                "steamdeck": config.get("steamdeck") == "1",
                                "size": depot_size,
                                "manifest_id": manifest_id,
                                "manifests": depot_data.get("manifests"),
                                "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                                "is_dlc": bool(dlc_appid),
                            }

                        public_branch = branches_raw.get("public", {})
                        build_id = public_branch.get("buildid") if isinstance(public_branch, dict) else None
                        time_updated = public_branch.get("timeupdated") if isinstance(public_branch, dict) else None
                        app_name = app_data.get("common", {}).get("name")
                        installdir = app_data.get("config", {}).get("installdir")
                        header_url = None
                        if include_header and appid_str.isdigit():
                            if explicit_route:
                                # Defensive isolation (not a proven leak:
                                # get_header_image_url is DB/string-only
                                # today): a routed metadata leg must not
                                # depend on the UI artwork helper at all, so
                                # no artwork lookup can ever bypass the
                                # required route. This is the same generic
                                # URL the helper's DB-miss fallback returns.
                                header_url = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid_str}/header.jpg"
                            else:
                                try:
                                    header_url = ImageFetcher.get_header_image_url(int(appid_str))
                                except Exception:
                                    header_url = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{appid_str}/header.jpg"

                        has_depots_in_dlc = depots_raw.get("hasdepotsindlc") in (1, "1", True)
                        listofdlc = (
                            app_data.get("extended", {}).get("listofdlc")
                            or app_data.get("common", {}).get("listofdlc")
                            or app_data.get("listofdlc")
                        )

                        return {
                            "appid": appid_str,
                            "depots": depot_info,
                            "branches": branches_raw,
                            "installdir": installdir,
                            "header_url": header_url,
                            "buildid": build_id,
                            "timeupdated": time_updated,
                            "name": app_name,
                            "type": app_data.get("common", {}).get("type"),
                            "parent": app_data.get("common", {}).get("parent"),
                            "releasestate": app_data.get("common", {}).get("releasestate", "released"),
                            "hasdepotsindlc": has_depots_in_dlc,
                            "listofdlc": listofdlc,
                        }
            else:
                logger.debug(f"SteamCMD API returned HTTP {res.status_code} for AppID {appid_str} (attempt {attempt+1}/{max_retries})")
        except Exception as e:
            if not explicit_route and isinstance(
                e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
            ):
                _steamcmd_note_failure(e)
            logger.debug(f"SteamCMD API request attempt {attempt+1}/{max_retries} failed for AppID {appid_str}: {_redact(e, proxy_url)}")

        if attempt < max_retries - 1:
            time.sleep(0.3)

    return {}


def batched_fetch_steamcmd_info(
    app_ids: List[str],
    max_workers: int = 50,
    on_progress: Optional[Callable[[int, int], None]] = None,
    include_header: bool = True,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, dict]:
    """
    Fetch app info for multiple AppIDs concurrently using SteamCMD REST API.
    Calls on_progress(completed, total) as each request finishes for real-time UI counters.
    Returns Dict[appid_str, app_info_dict].
    Benchmarked optimal: 50 workers / 3s timeout → ~30 apps/s, max latency ~1.5s.
    ``proxy_url``/``require_proxy`` are forwarded request-scoped to every
    per-app fetch; under ``require_proxy`` without a proxy no request runs.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "SteamCMD metadata request")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)}")
        return {}
    if not app_ids:
        return {}

    results = {}
    total = len(app_ids)
    completed = 0
    lock = threading.Lock()

    def _worker(appid_str):
        return appid_str, fetch_steamcmd_info(
            appid_str, include_header=include_header,
            **_proxy_kwargs(proxy_url, require_proxy),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(max_workers, total)) as executor:
        futures = [executor.submit(_worker, str(aid)) for aid in app_ids]
        for future in concurrent.futures.as_completed(futures):
            try:
                aid, data = future.result()
                with lock:
                    completed += 1
                    if data and (data.get("depots") or data.get("name")):
                        results[aid] = data
                    if on_progress:
                        try:
                            on_progress(completed, total)
                        except Exception:
                            pass
            except Exception as e:
                logger.debug(f"Error in batched SteamCMD worker: {_redact(e, proxy_url)}")

    logger.info(f"SteamCMD REST API fetched info for {len(results)}/{total} AppIDs")
    return results


class _StoreUnreachable(Exception):
    """The Store could not be asked (offline, proxy, 5xx, rate limit): no verdict."""


def _store_release_state(
    appid: str,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[str], str]:
    """(state, name) from the Store: "prerelease" if coming soon, "released" if out,
    None if the Store answered but does not know the app.

    Raises _StoreUnreachable when the Store could not be asked at all, so callers
    never mistake "offline" for "not on Steam". Under ``require_proxy``
    without a ``proxy_url`` the Store is not asked at all (unreachable, not
    "unknown app").
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Store release-state request")
    except Exception as e:
        raise _StoreUnreachable(_redact(e)) from None
    if require_proxy and not proxy_url:
        raise _StoreUnreachable(_proxy_refusal("Store release-state request"))
    try:
        resp = requests.get(
            f"https://store.steampowered.com/api/appdetails?appids={appid}",
            timeout=5,
            headers={"User-Agent": "Mozilla/5.0"},
            proxies=_proxies_for(proxy_url),
        )
    except Exception as e:
        raise _StoreUnreachable(_redact(e, proxy_url)) from None
    if resp.status_code != 200:
        raise _StoreUnreachable(f"HTTP {resp.status_code}")
    try:
        node = (resp.json() or {}).get(str(appid)) or {}
    except ValueError as e:
        raise _StoreUnreachable("bad JSON") from e
    if not node.get("success"):
        return None, ""
    data = node.get("data") or {}
    coming = (data.get("release_date") or {}).get("coming_soon")
    state = "prerelease" if coming else "released"
    return state, str(data.get("name") or "")


def resolve_dlc_release_states(
    dlc_ids,
    store_limit: int = 25,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, Tuple[str, str]]:
    """Verify release state for DLC app ids: ``{id: (state, source)}``.

    PICS (via steamcmd info) first; for apps PICS cannot return, the Store's
    coming_soon flag; otherwise "unpublished" (listed by the game but not on
    Steam). Blocking network calls: run off the UI thread.
    ``proxy_url``/``require_proxy`` route both lookups request-scoped; under
    ``require_proxy`` without a proxy nothing is asked and ``{}`` returns.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "DLC release-state lookup")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)}")
        return {}
    ids = [str(d) for d in dlc_ids if str(d).isdigit()]
    if not ids:
        return {}
    if require_proxy and not proxy_url:
        logger.warning(f"[SteamAPI] {_proxy_refusal('DLC release-state lookup')}")
        return {}
    results = batched_fetch_steamcmd_info(
        ids, include_header=False, **_proxy_kwargs(proxy_url, require_proxy)
    ) or {}
    # PICS only counts as having answered if it returned at least one app; an
    # empty result is "unreachable", not "none of these exist".
    pics_answered = any((v or {}).get("name") for v in results.values())
    out: Dict[str, Tuple[str, str]] = {}
    store_calls = 0
    for did in ids:
        info = results.get(did) or {}
        if info.get("name"):
            out[did] = (str(info.get("releasestate") or "released").lower(), "pics")
            continue
        if store_calls >= store_limit:
            continue  # left unverified; checked again next time (keeps the Store API happy)
        store_calls += 1
        try:
            state, _ = _store_release_state(did, **_proxy_kwargs(proxy_url, require_proxy))
        except _StoreUnreachable:
            if pics_answered:
                out[did] = ("unpublished", "none")  # PICS is up and does not have it
            # else: nothing reachable -> no verdict, stays unverified
            continue
        out[did] = (state or "unpublished", "store" if state else "none")
    return out


def expand_dlc_depots(
    app_info: dict,
    max_workers: int = 50,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> dict:
    """
    Enriches and expands DLC depots for the given app_info:
    1. For apps using `hasdepotsindlc: 1`, fetches child DLC AppIDs and merges their depots into `app_info["depots"]`.
    2. For apps with inline DLC depots (having `dlcappid`), resolves DLC names and labels them as `[DLC <dlcappid>] <DLC Name>`.

    ``proxy_url``/``require_proxy`` route the child lookups request-scoped;
    under ``require_proxy`` without a proxy the app is returned unexpanded
    (and not marked expanded) without any network access.
    """
    if not app_info or not isinstance(app_info, dict):
        return app_info

    if app_info.get("dlcs_expanded"):
        return app_info

    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "DLC depot expansion")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)} Returning app info unexpanded.")
        return app_info

    has_depots_in_dlc = app_info.get("hasdepotsindlc") in (1, "1", True)
    listofdlc = app_info.get("listofdlc")
    base_depots = app_info.setdefault("depots", {})

    # Extract DLC AppIDs from both listofdlc and child depot dlcappid attributes
    dlc_ids = set()
    if listofdlc:
        if isinstance(listofdlc, str):
            dlc_ids.update(x.strip() for x in listofdlc.split(",") if x.strip().isdigit())
        elif isinstance(listofdlc, list):
            dlc_ids.update(str(x) for x in listofdlc if str(x).isdigit())
        elif isinstance(listofdlc, int):
            dlc_ids.add(str(listofdlc))

    for d_id, d_info in base_depots.items():
        if isinstance(d_info, dict):
            d_appid = d_info.get("dlcappid")
            if d_appid and str(d_appid).isdigit():
                dlc_ids.add(str(d_appid))

    if not dlc_ids:
        app_info["dlcs_expanded"] = True
        return app_info

    if require_proxy and not proxy_url:
        logger.warning(
            f"[SteamAPI] {_proxy_refusal('DLC depot expansion')} "
            f"(App {app_info.get('appid') or app_info.get('name')}); returning unexpanded."
        )
        return app_info

    logger.info(
        f"[SteamAPI] App {app_info.get('appid') or app_info.get('name')}: "
        f"Resolving {len(dlc_ids)} child DLC(s) for depot enrichment..."
    )

    dlc_results = batched_fetch_steamcmd_info(
        list(dlc_ids), max_workers=max_workers, include_header=False,
        **_proxy_kwargs(proxy_url, require_proxy),
    )

    # PICS is authoritative for release state. Steam lists upcoming DLC in
    # listofdlc before publishing it, and PICS returns nothing for those apps;
    # they must never default to "released".
    pics_ok = {did for did in dlc_ids if (dlc_results.get(did) or {}).get("name")}
    for did in dlc_ids:
        entry = dlc_results.setdefault(did, {})
        if did in pics_ok:
            entry["releasestate"] = str(entry.get("releasestate") or "released").lower()
            entry["release_src"] = "pics"
            continue
        try:
            store_state, store_name = _store_release_state(
                did, **_proxy_kwargs(proxy_url, require_proxy)
            )
        except _StoreUnreachable:
            if pics_ok:
                entry["releasestate"] = "unpublished"   # PICS answered, just not for this app
                entry["release_src"] = "none"
            # else: offline -> leave unverified (re-checked later), never "unpublished"
            continue
        if store_name and not entry.get("name"):
            entry["name"] = store_name
        entry["releasestate"] = store_state or "unpublished"
        entry["release_src"] = "store" if store_state else "none"

    added_count = 0
    enriched_count = 0

    for dlc_id_str, dlc_data in dlc_results.items():
        if not isinstance(dlc_data, dict):
            continue
        dlc_name = dlc_data.get("name")
        dlc_rel = dlc_data.get("releasestate", "released")
        dlc_src = dlc_data.get("release_src")

        # 1. Enrich existing base depots referencing this DLC
        for d_id, d_info in base_depots.items():
            if not isinstance(d_info, dict):
                continue
            if str(d_info.get("dlcappid") or "") == str(dlc_id_str):
                d_info["is_dlc"] = True
                d_info["dlcappid"] = str(dlc_id_str)
                d_info["releasestate"] = dlc_rel
                d_info["release_src"] = dlc_src
                curr_name = d_info.get("name")
                if not curr_name or re.match(r"^Depot \d+$", str(curr_name), re.IGNORECASE):
                    if dlc_name:
                        d_info["name"] = f"[DLC {dlc_id_str}] {dlc_name}"
                    else:
                        d_info["name"] = f"DLC {dlc_id_str}"
                    enriched_count += 1
                if not d_info.get("oslist") and dlc_data.get("oslist"):
                    d_info["oslist"] = dlc_data.get("oslist")

        # 2. If hasdepotsindlc=1, merge child depots defined within the DLC app
        if has_depots_in_dlc:
            dlc_depots = dlc_data.get("depots", {})
            if isinstance(dlc_depots, dict):
                for d_id, d_info in dlc_depots.items():
                    d_id_str = str(d_id)
                    if not d_id_str.isdigit() or not isinstance(d_info, dict):
                        continue

                    merged_info = dict(d_info)
                    merged_info["is_dlc"] = True
                    merged_info["dlcappid"] = dlc_id_str
                    merged_info["releasestate"] = dlc_rel
                    merged_info["release_src"] = dlc_src
                    if not merged_info.get("name") and dlc_name:
                        merged_info["name"] = f"[DLC {dlc_id_str}] {dlc_name}"

                    if d_id_str not in base_depots:
                        merged_info["from_dlc_app"] = dlc_id_str
                        base_depots[d_id_str] = merged_info
                        added_count += 1
                    else:
                        for k, v in merged_info.items():
                            if v is not None and (base_depots[d_id_str].get(k) is None or base_depots[d_id_str].get(k) == ""):
                                base_depots[d_id_str][k] = v
                        # A zero-size placeholder base depot (e.g. Brotato
                        # 2868390: size "0", empty-manifest GID) must not
                        # shadow the DLC child's real size/GID.
                        _base_size = base_depots[d_id_str].get("size")
                        _base_zero = (
                            _base_size is None
                            or _base_size == 0
                            or (
                                isinstance(_base_size, str)
                                and _base_size.strip() in ("", "0")
                            )
                        )
                        if _base_zero and _positive_size_raw(
                            merged_info.get("size")
                        ) is not None:
                            for k in ("size", "manifest_id", "manifests"):
                                if k in merged_info and merged_info[k] is not None and merged_info[k] != "":
                                    base_depots[d_id_str][k] = merged_info[k]

    logger.info(
        f"[SteamAPI] Expanded/Enriched {added_count} added, {enriched_count} named DLC depot(s) from {len(dlc_results)} DLC(s). "
        f"Total depots now: {len(base_depots)}"
    )
    app_info["dlcs_expanded"] = True

    # Persist resolved depot enrichments into SQLite for instant local cache hits
    try:
        app_id_val = str(app_info.get("appid") or "")
        if app_id_val and app_id_val not in ("0", "N/A", "unknown"):
            from managers.db_manager import DatabaseManager
            db = DatabaseManager()
            enrichments_to_save = {}

            def _fmt_sz(b):
                try:
                    val = float(b)
                    for unit in ["B", "KB", "MB", "GB", "TB"]:
                        if val < 1024.0:
                            return f"{val:.2f} {unit}"
                        val /= 1024.0
                    return f"{val:.2f} PB"
                except Exception:
                    return ""

            for did, dinfo in base_depots.items():
                if isinstance(dinfo, dict) and dinfo.get("name"):
                    raw_sz = dinfo.get("size")
                    enrichments_to_save[str(did)] = {
                        "depot_id": str(did),
                        "name": dinfo.get("name"),
                        "oslist": dinfo.get("oslist"),
                        "osarch": dinfo.get("osarch"),
                        "size_str": _fmt_sz(raw_sz) if raw_sz and str(raw_sz).isdigit() else "",
                        "size_bytes": int(raw_sz) if raw_sz and str(raw_sz).isdigit() else 0,
                        "is_dlc": bool(dinfo.get("is_dlc")),
                        "dlcappid": dinfo.get("dlcappid"),
                        "releasestate": dinfo.get("releasestate", "released"),
                        "release_src": dinfo.get("release_src"),
                    }

            # Also persist child DLC metadata for depotless or unreleased DLCs
            for dlc_id_str, dlc_data in dlc_results.items():
                if str(dlc_id_str) not in enrichments_to_save and isinstance(dlc_data, dict):
                    enrichments_to_save[str(dlc_id_str)] = {
                        "depot_id": str(dlc_id_str),
                        "name": dlc_data.get("name") or f"DLC {dlc_id_str}",
                        "oslist": dlc_data.get("oslist"),
                        "osarch": dlc_data.get("osarch"),
                        "size_str": "0 B",
                        "size_bytes": 0,
                        "is_dlc": True,
                        "dlcappid": str(dlc_id_str),
                        "releasestate": dlc_data.get("releasestate", "released"),
                        "release_src": dlc_data.get("release_src"),
                    }

            if enrichments_to_save:
                db.save_depot_enrichments(app_id_val, enrichments_to_save)
    except Exception as e:
        logger.debug(f"[SteamAPI] Failed to cache depot enrichments in expand_dlc_depots: {e}")

    return app_info


_PLACEHOLDER_DEPOT_NAME_RE = re.compile(r"^(?:\[.*?\]\s*)?(?:Depot|DLC)\s+\d+$", re.IGNORECASE)


def _store_child_appids(
    app_id: str,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> List[str]:
    """Child app ids the Store lists for a base app (its ``dlc`` array).

    This is a superset of SteamCMD/PICS ``listofdlc``: soundtrack albums and
    other music apps linked with ``musicalbumforappid`` appear here but not
    in ``listofdlc``, so their depots (e.g. a soundtrack's) are invisible to
    :func:`expand_dlc_depots`. Returns [] when the Store cannot be asked —
    including under ``require_proxy`` without a proxy, where it is not
    asked at all.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Store child lookup")
    except Exception as e:
        logger.debug(f"[SteamAPI] {_redact(e)}")
        return []
    if require_proxy and not proxy_url:
        logger.debug(f"[SteamAPI] {_proxy_refusal('Store child lookup')}")
        return []
    appid_str = str(app_id)
    try:
        resp = requests.get(
            f"https://store.steampowered.com/api/appdetails?appids={appid_str}",
            timeout=5,
            headers={"User-Agent": "Mozilla/5.0"},
            proxies=_proxies_for(proxy_url),
        )
    except Exception as e:
        logger.debug(f"[SteamAPI] Store child lookup for App {appid_str} failed: {_redact(e, proxy_url)}")
        return []
    if resp.status_code != 200:
        logger.debug(f"[SteamAPI] Store child lookup for App {appid_str}: HTTP {resp.status_code}")
        return []
    try:
        node = (resp.json() or {}).get(appid_str) or {}
    except ValueError as e:
        logger.debug(f"[SteamAPI] Store child lookup for App {appid_str}: bad JSON: {e}")
        return []
    if not node.get("success"):
        return []
    dlc_ids = (node.get("data") or {}).get("dlc") or []
    return [str(d) for d in dlc_ids if str(d).isdigit() and str(d) != appid_str]


def _fmt_size_str(raw) -> str:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return ""
    from utils.text_format import format_size

    # Canonical renders bad input as "Unknown"; bad input historically
    # returned "" here, so map that one failure back.
    out = format_size(val)
    return "" if out == "Unknown" else out


def resolve_unresolved_depot_names(
    app_id,
    depot_ids,
    *,
    save_to_db: bool = True,
    _store_children=None,
    _child_info_fetcher=None,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, dict]:
    """Name depots that are still generic placeholders ("Depot <n>").

    Some depots in a manifest bundle belong to a child app the base app's
    SteamCMD/PICS data never lists — soundtrack albums are the common case
    (``musicalbumforappid`` instead of ``listofdlc``). No existing source
    (PICS, SteamCMD base info, SteamDB's base-app depot page) carries their
    names, so they surface as "Depot <n>" and name-based classification
    (soundtrack/DLC/artbook filtering) cannot see them. This resolves them
    through the Store's child list plus SteamCMD child info and returns
    enrichment records keyed by depot id, in the same field shape the depot
    selector already consumes (name, dlcappid, is_dlc, oslist/osarch,
    language, size, release state), so existing classification applies
    unchanged.

    Callers must gate this on placeholders actually remaining (see
    ``depot_metadata.needs_name``): with no unresolved depot ids this makes
    no network calls at all. Resolved records are persisted to the depot
    enrichment cache so later runs hit the DB instead of the network.

    ``_store_children`` / ``_child_info_fetcher`` are dependency-injection
    seams for tests; production defaults use the Store and SteamCMD.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "depot name resolution")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)}")
        return {}
    appid_str = str(app_id or "")
    wanted = {str(d) for d in (depot_ids or []) if str(d).isdigit()}
    if not appid_str.isdigit() or not wanted:
        return {}

    # Production defaults capture the request-scoped proxy route; injected
    # test seams keep their single-argument contract untouched.
    fetch_children = _store_children or (
        lambda aid: _store_child_appids(aid, **_proxy_kwargs(proxy_url, require_proxy))
    )
    child_ids = [c for c in (fetch_children(appid_str) or []) if str(c).isdigit() and str(c) != appid_str]
    if not child_ids:
        return {}

    fetch_info = _child_info_fetcher or (
        lambda ids: batched_fetch_steamcmd_info(
            ids, include_header=False, **_proxy_kwargs(proxy_url, require_proxy)
        )
    )
    child_infos = fetch_info(child_ids) or {}

    records: Dict[str, dict] = {}
    for child_id_str, child_info in child_infos.items():
        if not isinstance(child_info, dict):
            continue
        child_name = str(child_info.get("name") or "").strip()
        for did, dinfo in (child_info.get("depots") or {}).items():
            did_str = str(did)
            if did_str not in wanted or not isinstance(dinfo, dict):
                continue
            raw_name = str(dinfo.get("name") or "").strip()
            if raw_name and not _PLACEHOLDER_DEPOT_NAME_RE.match(raw_name):
                name = raw_name
            elif child_name:
                name = f"[DLC {child_id_str}] {child_name}"
            else:
                name = f"DLC {child_id_str}"
            raw_size = dinfo.get("size")
            size_bytes = 0
            if raw_size is not None and str(raw_size).isdigit():
                size_bytes = int(raw_size)
            records[did_str] = {
                "depot_id": did_str,
                "name": name,
                "dlcappid": str(child_id_str),
                "is_dlc": True,
                "oslist": dinfo.get("oslist"),
                "osarch": dinfo.get("osarch"),
                "language": dinfo.get("language"),
                "size_bytes": size_bytes,
                "size_str": _fmt_size_str(raw_size) if size_bytes else "",
                "releasestate": str(child_info.get("releasestate") or "released").lower(),
                "release_src": "pics" if child_name else "store",
            }

    if records:
        logger.info(
            f"[SteamAPI] Resolved {len(records)} placeholder depot(s) for App {appid_str} "
            f"via Store child apps: {sorted(records)}"
        )
        if save_to_db:
            try:
                DatabaseManager().save_depot_enrichments(appid_str, records)
            except Exception as e:
                logger.debug(f"[SteamAPI] Could not persist resolved depot enrichments for {appid_str}: {e}")
    return records


def get_depot_info_from_api(
    app_id,
    access_token=None,
    force_refresh=False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
):
    """App/depot metadata: DB cache, then live Steam PICS / SteamCMD / Web API.

    Proxy routing: the shared anonymous Steam CM (PICS) client cannot be
    routed per-request safely (one global client, concurrent jobs), so under
    an explicit ``proxy_url`` it is skipped entirely and the proxy-capable
    SteamCMD HTTP API (plus the Store Web API) is used instead. The local DB
    cache is served without network under a *valid* routing mode. The
    route is normalized+validated first: with ``require_proxy=True`` and
    no (or a blank/malformed) ``proxy_url`` the call fails closed before
    the cache is even consulted (never a direct request). Defaults
    preserve the legacy route exactly.
    """
    # Normalize+validate the explicit route FIRST, before the DB branch:
    # a required-but-blank or malformed route refuses here (RuntimeError /
    # ValueError, credential-safe messages) and never reaches any tier.
    proxy_url = _normalize_route(proxy_url, require_proxy, "Steam depot metadata lookup")

    # 1. Try to get complete info from DB first (unless force_refresh is requested)
    db = DatabaseManager()
    db_data = db.get_app_info(app_id) if not force_refresh else None

    has_valid_name = False
    if db_data and db_data.get("name"):
        current_name = db_data["name"]
        is_generic = re.match(
            r"^App[ _]?" + str(app_id) + r"$", current_name, re.IGNORECASE
        )
        if not is_generic:
            has_valid_name = True

    has_manifest_gids = False
    if db_data and db_data.get("depots"):
        for d in db_data["depots"].values():
            if isinstance(d, dict) and (d.get("manifest_id") or d.get("manifests")):
                has_manifest_gids = True
                break

    if db_data and db_data.get("depots") and has_valid_name and has_manifest_gids:
        if db_data.get("hasdepotsindlc") and not db_data.get("dlcs_expanded"):
            db_data = expand_dlc_depots(
                db_data, **_proxy_kwargs(proxy_url, require_proxy)
            )
            db.upsert_app_info(app_id, db_data)
        logger.info(f"Loaded AppID {app_id} from database.")
        return db_data

    if db_data and not has_valid_name:
        logger.info(
            f"Cached data for AppID {app_id} has generic/missing name. Forcing API refresh."
        )

    if require_proxy and not proxy_url:
        # Unreachable: _normalize_route above already refused this shape
        # before the DB branch. Kept as a defensive fail-closed guard.
        raise RuntimeError(
            _proxy_refusal(f"Steam depot metadata lookup for AppID {app_id}")
        )

    # 2. Fetch remote app info according to update_check_api_provider setting
    from utils.settings import get_settings
    settings = get_settings()
    update_provider = settings.value("update_check_api_provider", "auto", type=str)

    final_data = None
    if proxy_url:
        # Explicit per-request route: live CM/PICS is skipped (shared client,
        # unproxyable per-request) in favour of the SteamCMD HTTP API.
        logger.debug(
            f"Fetching app info for AppID {app_id} using SteamCMD REST API via explicit proxy..."
        )
        steamcmd_data = fetch_steamcmd_info(
            app_id, proxy_url=proxy_url, require_proxy=require_proxy
        )
        if steamcmd_data and steamcmd_data.get("depots"):
            final_data = steamcmd_data
    elif update_provider == "steamcmd":
        # SteamCMD primary
        logger.debug(f"Fetching app info for AppID {app_id} using SteamCMD REST API...")
        steamcmd_data = fetch_steamcmd_info(app_id)
        if steamcmd_data and steamcmd_data.get("depots"):
            final_data = steamcmd_data
        elif SteamClient:
            logger.debug(f"SteamCMD returned no depots for AppID {app_id}; silently falling back to live Steam PICS...")
            try:
                steam_client_data = _fetch_with_steam_client(app_id, access_token)
                if steam_client_data and steam_client_data.get("depots"):
                    final_data = steam_client_data
            except Exception as e:
                logger.debug(f"PICS fallback error for AppID {app_id}: {_redact(e, proxy_url)}")
    else:
        # "auto" or "steampics": live Steam PICS primary
        if SteamClient:
            logger.debug(f"Fetching app info for AppID {app_id} using live Steam PICS...")
            try:
                steam_client_data = _fetch_with_steam_client(app_id, access_token)
                if steam_client_data and steam_client_data.get("depots"):
                    final_data = steam_client_data
            except Exception as e:
                logger.debug(f"PICS fetch error for AppID {app_id}: {_redact(e, proxy_url)}")

        # Smooth and silent fallback to SteamCMD
        if not final_data:
            logger.debug(f"Live Steam PICS returned no depots for AppID {app_id}; seamlessly falling back to SteamCMD REST API...")
            steamcmd_data = fetch_steamcmd_info(app_id)
            if steamcmd_data and steamcmd_data.get("depots"):
                final_data = steamcmd_data

    web_api_data = _fetch_with_web_api(
        app_id, **_proxy_kwargs(proxy_url, require_proxy)
    )
    if not final_data:
        logger.warning(
            f"Steam PICS and SteamCMD failed for AppID {app_id}. Falling back to public Web API."
        )
        final_data = web_api_data

    if web_api_data.get("header_url"):
        if final_data.get("header_url") != web_api_data.get("header_url"):
            final_data["header_url"] = web_api_data["header_url"]
    elif not final_data.get("header_url"):
        logger.warning("Header URL not found in Web API or steam.client.")

    if not final_data.get("name") and web_api_data.get("name"):
        logger.info("Using Web API fallback for game name.")
        final_data["name"] = web_api_data["name"]

    if final_data:
        final_data = expand_dlc_depots(
            final_data, **_proxy_kwargs(proxy_url, require_proxy)
        )
        db.upsert_app_info(app_id, final_data)

    return final_data


def get_app_depots(
    app_id: str,
    access_token: str = None,
    force_refresh: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> dict:
    """Fetch all depots for an app from Steam PICS / API (see get_depot_info_from_api)."""
    proxy_url = _normalize_route(proxy_url, require_proxy, "Steam depot metadata lookup")
    data = get_depot_info_from_api(
        app_id, access_token=access_token, force_refresh=force_refresh,
        **_proxy_kwargs(proxy_url, require_proxy),
    )
    if isinstance(data, dict):
        return data.get("depots", {})
    return {}


def _raw_pics_get_product_info(client, apps=None, packages=None):
    """Minimal ClientPICSProductInfoRequest round-trip on a live client.

    Used only when the installed steam-py build cannot run its own
    ``get_product_info`` (its ``CMsgClientPICSProductInfoRequest`` lacks
    the ``supports_package_tokens`` field that helper unconditionally
    sets, raising AttributeError before anything is sent — observed with
    Arch's python-steam on Python 3.14). Returns the same
    ``{"apps": …, "packages": …}`` shape as ``get_product_info``.
    """
    from steam.core.msg import MsgProto
    from steam.enums.emsg import EMsg

    import vdf

    apps = [apps] if isinstance(apps, (int, str, dict)) else (apps or [])
    packages = [packages] if isinstance(packages, (int, str, dict)) else (packages or [])
    if not apps and not packages:
        return {"apps": {}, "packages": {}}

    message = MsgProto(EMsg.ClientPICSProductInfoRequest)
    for app in apps:
        app_info = message.body.apps.add()
        if isinstance(app, dict):
            app_info.appid = int(app.get("appid", 0))
            if app.get("access_token") is not None:
                app_info.access_token = app["access_token"]
        else:
            app_info.appid = int(app)
    for package in packages:
        package_info = message.body.packages.add()
        if isinstance(package, dict):
            package_info.packageid = int(package.get("packageid", 0))
            if package.get("access_token") is not None:
                package_info.access_token = package["access_token"]
        else:
            package_info.packageid = int(package)
    message.body.meta_data_only = False
    message.body.num_prev_failed = 0

    job_id = client.send_job(message)
    data = {"apps": {}, "packages": {}}
    while True:
        chunk = client.wait_event(job_id, timeout=15, raises=True)[0].body
        for app in chunk.apps:
            if app.buffer:
                data["apps"][app.appid] = vdf.loads(
                    app.buffer[:-1].decode("utf-8", "replace")
                )["appinfo"]
            else:
                data["apps"][app.appid] = {}
            data["apps"][app.appid]["_missing_token"] = app.missing_token
            data["apps"][app.appid]["_change_number"] = app.change_number
            data["apps"][app.appid]["_sha"] = app.sha.hex() if app.sha else ""
            data["apps"][app.appid]["_size"] = app.size
        for pkg in chunk.packages:
            if pkg.buffer:
                data["packages"][pkg.packageid] = vdf.binary_loads(
                    pkg.buffer[4:]
                ).get(str(pkg.packageid), {})
            else:
                data["packages"][pkg.packageid] = {}
            data["packages"][pkg.packageid]["_missing_token"] = pkg.missing_token
            data["packages"][pkg.packageid]["_change_number"] = pkg.change_number
            data["packages"][pkg.packageid]["_sha"] = pkg.sha.hex() if pkg.sha else ""
            data["packages"][pkg.packageid]["_size"] = pkg.size
        if not chunk.response_pending:
            break
    return data


def _execute_pics_product_info(worker, request_list=None, timeout=15, packages=None):
    """Run get_product_info on the worker, with the raw fallback above."""
    request_apps = (
        [request_list] if isinstance(request_list, (int, str, dict)) else (request_list or [])
    )
    request_packages = (
        [packages] if isinstance(packages, (int, str, dict)) else (packages or [])
    )
    # The supports_package_tokens failure is a property of the installed
    # steam-py build, not of a single query: once a worker has seen it, go
    # straight to the raw request instead of repeating the known error
    # (and its log line) on every batch.
    if getattr(worker, "_pics_package_tokens_unsupported", False) is not True:
        primary_kwargs = {
            "apps": request_apps,
            "timeout": timeout,
            "auto_access_tokens": False,
        }
        if request_packages:
            primary_kwargs["packages"] = request_packages
        try:
            return worker.execute("get_product_info", **primary_kwargs)
        except AttributeError as err:
            if "supports_package_tokens" not in str(err):
                raise
            logger.debug(
                "[SteamAPI] get_product_info unavailable in this steam build "
                "(%s); falling back to raw PICS request",
                err,
            )
            try:
                worker._pics_package_tokens_unsupported = True
            except Exception:
                pass
    if SteamClient is not None and not hasattr(SteamClient, "_assella_raw_pics"):
        def _raw_method(self, apps=None, packages=None):
            return _raw_pics_get_product_info(self, apps or [], packages or [])

        SteamClient._assella_raw_pics = _raw_method
    raw_kwargs = {"apps": request_apps, "timeout": max(timeout or 15, 20)}
    if request_packages:
        raw_kwargs["packages"] = request_packages
    return worker.execute("_assella_raw_pics", **raw_kwargs)


def _fetch_with_steam_client(
    app_id, access_token=None, *, proxy_url: Optional[str] = None, require_proxy: bool = False
):
    """Live CM/PICS fetch on the shared anonymous client.

    The shared client connection cannot be routed per-request, so under an
    explicit proxy route this refuses (returns {}) instead of querying CM
    outside the job's proxy — callers use the SteamCMD HTTP path instead.
    The Rust ``pics`` subcommand (proxy-capable, anonymous) is tried first;
    a numeric access token is forwarded to it over stdin. Only a miss falls
    through to the refusal/Python path above.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "live Steam CM/PICS lookup")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)} Live PICS skipped.")
        return {}
    try:
        try:
            int_app_id = int(app_id)
        except (ValueError, TypeError):
            logger.error(
                f"Invalid AppID format: '{app_id}'. Cannot convert to integer."
            )
            return {}

        app_data = None
        # Rust-first: the omega_factor `pics` subcommand can honor proxy
        # routes the shared Python CM client cannot; a numeric access token
        # is forwarded to it over stdin. Non-numeric tokens keep the Python
        # path below, which is the only one that can send them.
        token_int = None
        if access_token:
            try:
                token_int = int(access_token)
            except (ValueError, TypeError):
                token_int = None
        if not access_token or token_int is not None:
            omega_kwargs = {
                "proxy": proxy_url,
                "require_proxy": require_proxy,
                "timeout": 45,
            }
            if token_int is not None:
                omega_kwargs["access_tokens"] = {int_app_id: token_int}
            try:
                res = omega_pics([int_app_id], **omega_kwargs)
            except Exception as e:
                logger.debug(
                    f"[SteamAPI] omega pics helper failed ({_redact(e)}); "
                    "falling back to Python PICS."
                )
                res = None
            if res is not None:
                candidate = None
                if res.ok and isinstance(res.data, dict):
                    apps_map = res.data.get("apps", {})
                    if isinstance(apps_map, dict):
                        candidate = apps_map.get(str(int_app_id))
                    if (
                        isinstance(candidate, dict)
                        and candidate
                        and int_app_id not in (res.data.get("missing_tokens") or [])
                        and int_app_id not in (res.data.get("unknown_apps") or [])
                    ):
                        app_data = candidate
                if app_data is None:
                    missing = (res.data.get("missing_tokens") or []) if isinstance(res.data, dict) else []
                    unknown = (res.data.get("unknown_apps") or []) if isinstance(res.data, dict) else []
                    logger.debug(
                        f"[SteamAPI] omega pics miss for app {int_app_id} "
                        f"ok={res.ok} kind={res.error_kind} detail={res.detail} "
                        f"missing_tokens={missing} unknown_apps={unknown}; "
                        "falling back to Python PICS."
                    )

        if app_data is None:
            if proxy_url or require_proxy:
                logger.warning(
                    f"[SteamAPI] {_proxy_refusal('live Steam CM/PICS lookup')} "
                    "Live PICS skipped; use the proxy-capable SteamCMD HTTP API."
                )
                return {}
            if not SteamClient:
                return {}

            # Build request list with token if provided (similar to mani.py)
            if access_token:
                # Convert token to int if it's a numeric string
                try:
                    token_int = int(access_token)
                    request_list = [{"appid": int_app_id, "access_token": token_int}]
                    logger.debug(f"Using access token for AppID {app_id}")
                except (ValueError, TypeError):
                    # If token is not numeric, use as string
                    request_list = [{"appid": int_app_id, "access_token": access_token}]
                    logger.debug(f"Using non-numeric access token for AppID {app_id}")
            else:
                request_list = [int_app_id]

            worker = get_steam_worker()
            result = _execute_pics_product_info(worker, request_list, timeout=12)
            try:
                cleaned_result = json.loads(json.dumps(result, default=str))
            except Exception as e:
                logger.error(f"Failed to 'clean' the raw steam.client response: {e}")
                cleaned_result = {}
            app_data = cleaned_result.get("apps", {}).get(str(int_app_id), {})
        depot_info = {}
        installdir = None
        header_url = None
        build_id = None
        app_name = None
        open_branches = {}
        common_data = {}

        if app_data:
            common_data = app_data.get("common", {})
            app_name = common_data.get("name")

            installdir = app_data.get("config", {}).get("installdir")
            header_path_fragment = common_data.get("header_image", {}).get("english")
            if header_path_fragment:
                header_url = ImageFetcher.get_header_image_url(int_app_id)
                logger.debug(f"Found header image URL: {header_url}")

            open_branches = {}
            branches_data = (
                app_data.get("depots", {}).get("branches", {})
                if isinstance(app_data.get("depots"), dict)
                else {}
            )
            if isinstance(branches_data, dict):
                for branch_name, branch_dict in branches_data.items():
                    if isinstance(branch_dict, dict) and branch_dict.get("pwdrequired") != "1":
                        open_branches[branch_name] = {
                            "buildid": branch_dict.get("buildid"),
                            "timeupdated": branch_dict.get("timeupdated"),
                            "description": branch_dict.get("description", ""),
                        }
            public_branch = (
                app_data.get("depots", {})
                .get("branches", {})
                .get("public", {})
            )
            build_id = public_branch.get("buildid")
            if build_id:
                logger.info(f"Found public buildid: {build_id}")
            else:
                logger.warning("Public buildid not found.")

            depots_data = app_data.get("depots", {})
            for key, value in depots_data.items():
                if key.isdigit() and isinstance(value, dict):
                    depot_id = key
                    depot_name = value.get("name")
                    oslist = value.get("config", {}).get("oslist")

                    # Handle manifests dictionary
                    manifests_dict = value.get("manifests", {})
                    manifest_id = None
                    public_manifest = None
                    if isinstance(manifests_dict, dict):
                        public_manifest = manifests_dict.get("public")
                        if isinstance(public_manifest, dict):
                            manifest_id = public_manifest.get("gid")
                        elif isinstance(public_manifest, (str, int)):
                            manifest_id = str(public_manifest)

                    # Also store the raw manifests dictionary for branch resolution
                    raw_manifests = manifests_dict if isinstance(manifests_dict, dict) else {}

                    # Extract raw size directly from API or manifest entries.
                    # "0" is truthy but means unknown/placeholder: only a
                    # positive size wins, else store int 0 below.
                    raw_size = _positive_size_raw(value.get("maxsize"))
                    if raw_size is None and isinstance(public_manifest, dict):
                        raw_size = _positive_size_raw(
                            public_manifest.get("size")
                        ) or _positive_size_raw(public_manifest.get("download"))
                    if raw_size is None and isinstance(manifests_dict, dict):
                        for m_entry in manifests_dict.values():
                            if isinstance(m_entry, dict):
                                raw_size = _positive_size_raw(
                                    m_entry.get("size")
                                ) or _positive_size_raw(m_entry.get("download"))
                                if raw_size is not None:
                                    break
                    if raw_size is None:
                        raw_size = 0
                    logger.debug(
                        f"Depot {depot_id}: Found raw size from API: {raw_size} (Type: {type(raw_size)})"
                    )
                    logger.debug(
                        f"Depot {depot_id}: Found manifest_id: {manifest_id}"
                    )

                    dlc_appid = value.get("dlcappid")
                    depot_info[depot_id] = {
                        "name": depot_name,
                        "oslist": oslist,
                        "osarch": (value.get("config", {}).get("osarch") if isinstance(value.get("config"), dict) else None) or value.get("osarch"),
                        "language": None,
                        "steamdeck": False,
                        "size": raw_size,
                        "manifest_id": manifest_id,
                        "manifests": raw_manifests,
                        "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                        "is_dlc": bool(dlc_appid),
                    }

        listofdlc = (
            app_data.get("extended", {}).get("listofdlc")
            or app_data.get("common", {}).get("listofdlc")
            or app_data.get("listofdlc")
        )

        # Whether this app has DLC depots.
        #
        # The Web API exposes an explicit `hasdepotsindlc` flag, but the
        # steam.client/PICS payload does NOT - its depots map only contains
        # baselanguages / workshopdepot / branches / privatebranches plus the
        # numeric depot ids. Reading the flag from there always yielded False,
        # so every game fetched over PICS was recorded as having no DLC, and
        # expand_dlc_depots() - which gates on this flag - silently did nothing.
        #
        # Verified on Two Point Museum (2185060): PICS returned 18 depots
        # carrying `dlcappid` and 47 entries in extended.listofdlc, yet the row
        # was stored with hasdepotsindlc=0, so its depots never expanded and
        # appeared missing in depot selection.
        #
        # Derive it from the depot data itself, which is the authoritative
        # signal on both transports, and fall back to the explicit flag.
        depots_with_dlc = any(
            isinstance(v, dict) and v.get("dlcappid")
            for k, v in app_data.get("depots", {}).items()
            if k.isdigit()
        )
        has_depots_in_dlc = (
            depots_with_dlc
            or bool(listofdlc)
            or app_data.get("depots", {}).get("hasdepotsindlc") in (1, "1", True)
            or app_data.get("hasdepotsindlc") in (1, "1", True)
        )

        # PICS returns `baselanguages`: a {"english": 2054971, ...} map naming
        # the depot that carries each language. It is the only authoritative
        # way to tell a language depot from real content, but it was read from
        # app_data and then dropped here, so downstream code had to guess from
        # size and name - which made ~730-byte language depots look like
        # content that Hubcap had "lost" (Dragon's Dogma 2, 2054970, reported 8
        # phantom missing depots that were all language files).
        baselanguages = {}
        _raw_langs = app_data.get("depots", {}).get("baselanguages")
        if isinstance(_raw_langs, dict):
            for lang_name, lang_depot in _raw_langs.items():
                try:
                    baselanguages[str(lang_name).lower()] = str(int(lang_depot))
                except (TypeError, ValueError):
                    continue

        api_data = {
            "appid": str(int_app_id),
            "name": app_name,
            "depots": depot_info,
            "installdir": installdir,
            "header_url": header_url,
            "buildid": build_id,
            "branches": open_branches,
            "type": common_data.get("type"),
            "parent": common_data.get("parent"),
            "releasestate": common_data.get("releasestate", "released"),
            "baselanguages": baselanguages,
            "hasdepotsindlc": has_depots_in_dlc,
            "listofdlc": listofdlc,
        }
        if api_data and (
            api_data.get("depots") or api_data.get("buildid") or api_data.get("name")
        ):
            logger.info("steam.client fetch successful.")
            return api_data
        else:
            logger.warning("steam.client fetch returned no meaningful data.")
    except (TimeoutError, ConnectionError) as e:
        logger.warning(
            f"Steam PICS fetch unavailable ({e}); falling back to alternative providers."
        )
        return {}
    except BaseException as e:
        logger.error(
            f"An unexpected error occurred in _fetch_with_steam_client: {e}",
            exc_info=True,
        )
        # Do not discard the shared client on query errors to prevent login-spamming
        pass
    logger.error("steam.client fetch failed.")
    return {}


def find_branch_for_buildid(
    appid: str,
    buildid: str,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Optional[str]:
    """
    Looks up live Steam PICS branch metadata for an appid and identifies which branch
    corresponds to the given buildid.
    Returns branch name (e.g. 'testingbranch', 'public') or None if not found/matched.
    ``proxy_url``/``require_proxy`` are forwarded to :func:`get_app_branches`.
    """
    if not appid or not buildid:
        return None
    try:
        branches = get_app_branches(
            str(appid), **_proxy_kwargs(proxy_url, require_proxy)
        )
        if isinstance(branches, dict):
            for b_name, b_info in branches.items():
                if isinstance(b_info, dict) and str(b_info.get("buildid")) == str(buildid):
                    logger.info(f"[SteamAPI] Steam PICS matched buildid {buildid} -> branch '{b_name}' for AppID {appid}")
                    return b_name
    except BaseException as e:
        logger.debug(f"[SteamAPI] Failed to lookup branch for buildid {buildid}: {e}")
    return None


def _fetch_with_web_api(
    app_id, proxy_url: Optional[str] = None, require_proxy: bool = False
):
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Store Web API lookup")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)}")
        return {}
    if require_proxy and not proxy_url:
        logger.warning(f"[SteamAPI] {_proxy_refusal('Store Web API lookup')}")
        return {}
    url = "https://store.steampowered.com/api/appdetails"
    params = {"appids": app_id}
    try:
        response = requests.get(
            url, params=params, timeout=15, proxies=_proxies_for(proxy_url)
        )
        response.raise_for_status()
        data = response.json()
        return _parse_web_api_response(app_id, data)
    except requests.exceptions.RequestException as e:
        logger.error(f"Web API request failed for AppID {app_id}: {_redact(e, proxy_url)}")
    return {}


def _parse_web_api_response(app_id, data):
    depot_info = {}
    installdir = None
    header_url = None
    app_name = None
    app_data_wrapper = data.get(str(app_id))
    if app_data_wrapper and app_data_wrapper.get("success"):
        app_data = app_data_wrapper.get("data", {})
        installdir = app_data.get("install_dir")
        header_url = app_data.get("header_image")
        app_name = app_data.get("name")
        depots = app_data.get("depots", {})
        for depot_id, depot_data in depots.items():
            if not isinstance(depot_data, dict):
                continue
            size_str = depot_data.get("max_size")
            logger.debug(f"Depot {depot_id} (Web API): Found raw size: {size_str}")
            depot_info[depot_id] = {
                "name": depot_data.get("name"),
                "oslist": None,
                "language": None,
                "steamdeck": False,
                "size": size_str,
            }
    return {
        "depots": depot_info,
        "installdir": installdir,
        "header_url": header_url,
        "name": app_name,
    }


def _summarize_product_info_result(cleaned_result, int_appids) -> Dict[str, dict]:
    """Map parsed PICS product info onto the per-app summary callers consume.

    Shared by the Python worker loop and the Rust omega path so both
    transports produce identical fields - including the empty/missing
    ``app_data`` edge behavior (an entry with empty fields, not a skipped app).
    """
    apps_data = cleaned_result.get("apps", {}) if isinstance(cleaned_result, dict) else {}
    summary: Dict[str, dict] = {}
    for int_appid in int_appids:
        appid_str = str(int_appid)
        app_data = apps_data.get(appid_str, {})
        build_id = None
        app_name = None
        time_updated = None

        # Parse the app data
        depot_info = {}
        depots = {}
        branches = {}
        if app_data:
            app_name = app_data.get("common", {}).get("name")
            try:
                public_branch = (
                    app_data.get("depots", {})
                    .get("branches", {})
                    .get("public", {})
                )
                if isinstance(public_branch, dict):
                    build_id = public_branch.get("buildid")
                    time_updated = public_branch.get("timeupdated")
            except AttributeError:
                pass

            depots = app_data.get("depots", {}) if isinstance(app_data.get("depots"), dict) else {}
            branches = depots.get("branches", {}) if isinstance(depots.get("branches"), dict) else {}

            for depot_id, depot_data in depots.items():
                if not isinstance(depot_data, dict):
                    continue
                config = depot_data.get("config", {})
                manifests = depot_data.get("manifests", {})
                manifest_public = manifests.get("public", {})

                manifest_id = (
                    manifest_public.get("gid")
                    if isinstance(manifest_public, dict)
                    else manifest_public
                )

                dlc_appid = depot_data.get("dlcappid")
                depot_info[depot_id] = {
                    "name": depot_data.get("name"),
                    "oslist": config.get("oslist"),
                    "osarch": config.get("osarch") or depot_data.get("osarch"),
                    "language": config.get("language"),
                    "steamdeck": config.get("steamdeck") == "1",
                    "size": None,
                    "manifest_id": manifest_id,
                    "manifests": depot_data.get("manifests"),
                    "dlcappid": str(dlc_appid) if dlc_appid is not None else None,
                    "is_dlc": bool(dlc_appid),
                }

        summary[appid_str] = {
            "depots": depot_info,
            "branches": branches,
            "installdir": app_data.get("config", {}).get("installdir") if app_data else None,
            "header_url": (
                ImageFetcher.get_header_image_url(int_appid)
                if app_data
                else None
            ),
            "buildid": build_id,
            "timeupdated": time_updated,
            "name": app_name,
            "listofdlc": (
                app_data.get("extended", {}).get("listofdlc", "")
                or app_data.get("common", {}).get("listofdlc", "")
                or app_data.get("listofdlc", "")
            ) if app_data else "",
            "hasdepotsindlc": depots.get("hasdepotsindlc") in (1, "1", True),
        }
    return summary


def batched_get_product_info(
    appid_list,
    access_tokens=None,
    batch_size=20,
    rate_limit_delay=0.3,
    is_cancelled=None,
    request_timeout=25,
    on_progress=None,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
    total_timeout: Optional[float] = None,
    omega_only: bool = False,
):
    """Batched live CM/PICS lookup on the shared client.

    The shared client cannot be routed per-request, so under an explicit
    proxy route this refuses before any CM traffic and returns {} — callers
    use :func:`batched_fetch_steamcmd_info` with the same kwargs instead.

    The Rust ``omega_factor pics`` path is tried first (one call for the
    whole list; access tokens go over stdin) and needs no shared client.
    ``total_timeout`` bounds that call (default: twice ``request_timeout``,
    at least 20s) and ``omega_only`` returns {} instead of falling back to
    the Python worker when it misses.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "batched live Steam CM/PICS lookup")
    except Exception as e:
        logger.warning(f"[SteamAPI] {_redact(e)}")
        return {}
    if proxy_url or require_proxy:
        logger.warning(
            f"[SteamAPI] {_proxy_refusal('batched live Steam CM/PICS lookup')} "
            "Use batched_fetch_steamcmd_info with proxy_url instead."
        )
        return {}
    if access_tokens is None:
        access_tokens = {}
    if not SteamClient:
        logger.warning("SteamClient not available, cannot perform batched fetch")
        return {}

    if not appid_list:
        logger.warning("Empty appid_list provided to batched_get_product_info")
        return {}

    # Omega-first: one Rust PICS call for the whole list needs no shared
    # Python client. Any miss falls through to the batched Python loop below
    # unchanged (or returns {} when the caller asked for omega only).
    if is_cancelled and is_cancelled():
        return {}

    omega_int_appids = []
    for appid in appid_list:
        try:
            omega_int_appids.append(int(appid))
        except (ValueError, TypeError):
            logger.error(f"Invalid AppID: '{appid}'")

    if omega_int_appids:
        omega_tokens = {}
        tokens_usable = True
        for int_appid in omega_int_appids:
            token = access_tokens.get(str(int_appid))
            if token is None:
                continue
            try:
                token_int = int(token)
            except (ValueError, TypeError):
                tokens_usable = False
                break
            if isinstance(token, bool) or token_int < 0:
                tokens_usable = False
                break
            omega_tokens[int_appid] = token_int

        if not tokens_usable:
            logger.debug(
                "[SteamAPI] Unusable access token for omega pics batch; "
                "using the Python PICS path."
            )
        else:
            omega_timeout = (
                total_timeout
                if total_timeout is not None
                else max(20.0, float(request_timeout or 15) * 2)
            )
            res = None
            try:
                res = omega_pics(
                    omega_int_appids,
                    access_tokens=omega_tokens or None,
                    follow_depotfromapp=False,
                    timeout=omega_timeout,
                )
            except Exception as e:
                logger.debug(
                    f"[SteamAPI] omega pics batch failed ({_redact(e)}); "
                    "falling back to Python PICS."
                )
            if res is not None and res.ok and isinstance(res.data, dict):
                logger.debug(
                    f"[SteamAPI] omega pics batch resolved {len(omega_int_appids)} appid(s)."
                )
                summary = _summarize_product_info_result(res.data, omega_int_appids)
                if on_progress:
                    try:
                        on_progress(len(appid_list), len(appid_list))
                    except Exception:
                        pass
                return summary
            if res is not None:
                logger.debug(
                    f"[SteamAPI] omega pics batch miss kind={res.error_kind} "
                    f"detail={res.detail}; falling back to Python PICS."
                )
        if omega_only:
            return {}
    elif omega_only:
        return {}

    logger.info(
        f"Starting batched fetch for {len(appid_list)} appids (batch_size={batch_size})"
    )

    # Split appids into batches
    batches = []
    for i in range(0, len(appid_list), batch_size):
        batch = appid_list[i : i + batch_size]
        batches.append(batch)

    logger.info(f"Split into {len(batches)} batches")

    all_results = {}
    failed_appids = []
    processed_count = 0

    global _batched_consecutive_failures

    # Process each batch
    aborted = False
    for batch_idx, batch_appids in enumerate(batches):
        if is_cancelled and is_cancelled():
            logger.info("Batched fetch cancelled before batch execution")
            break

        # Convert appids to integers
        int_appids = []
        for appid in batch_appids:
            try:
                int_appids.append(int(appid))
            except (ValueError, TypeError):
                logger.error(f"Invalid AppID: '{appid}'")
                failed_appids.append(appid)

        if not int_appids:
            continue

        # Build request list with access tokens if available
        request_list = []
        for appid in int_appids:
            appid_str = str(appid)
            token = access_tokens.get(appid_str)
            if token:
                try:
                    request_list.append({"appid": appid, "access_token": int(token)})
                except (ValueError, TypeError):
                    request_list.append(appid)
            else:
                request_list.append(appid)

        # Retry loop for fallback mechanism
        batch_success = False
        max_batch_retries = 2
        for attempt in range(max_batch_retries):
            try:
                worker = get_steam_worker()
                result = _execute_pics_product_info(worker, request_list, timeout=request_timeout)

                # Process results
                if result and isinstance(result, dict):
                    cleaned_result = json.loads(json.dumps(result, default=str))
                    all_results.update(
                        _summarize_product_info_result(cleaned_result, int_appids)
                    )
                batch_success = True
                break

            except BaseException as e:
                if isinstance(e, (KeyboardInterrupt, SystemExit)):
                    raise
                logger.error(f"Batch {batch_idx + 1} (attempt {attempt + 1}/{max_batch_retries}): Error during fetch: {e}")
                if attempt + 1 < max_batch_retries and isinstance(e, (ConnectionError, TimeoutError)):
                    logger.info("Retrying batch after brief connection recovery pause...")
                    time.sleep(1.0)
                    continue
                if isinstance(e, (ConnectionError, TimeoutError)):
                    logger.warning("Steam PICS connection lost and reconnect failed. Aborting remaining batches.")
                    for rem_idx in range(batch_idx, len(batches)):
                        failed_appids.extend(batches[rem_idx])
                    aborted = True
                    break

        if aborted:
            # Remaining batches (including this one) were already recorded as
            # failed. Stop here instead of retrying every one against a dead
            # connection and counting them twice.
            break

        if not batch_success:
            failed_appids.extend(batch_appids)
            # Track backpressure
            with _batched_failure_lock:
                _batched_consecutive_failures += 1

            # Delay before next batch, with backoff on consecutive failures
            if is_cancelled and is_cancelled():
                logger.info("Batched fetch cancelled after batch execution")
                break

            if batch_idx < len(batches) - 1:
                delay = BACKOFF_BASE
                with _batched_failure_lock:
                    delay = min(BACKOFF_BASE * (BACKOFF_MULTIPLIER ** _batched_consecutive_failures), BACKOFF_MAX)
                logger.info(f"Backoff: waiting {delay:.1f}s before next batch (failures={_batched_consecutive_failures})")
                time.sleep(delay)
        else:
            # Success — decay backpressure
            with _batched_failure_lock:
                if _batched_consecutive_failures > 0:
                    _batched_consecutive_failures -= 1
            # Normal rate limiting between successful batches
            if batch_idx < len(batches) - 1 and rate_limit_delay > 0:
                time.sleep(rate_limit_delay)

        processed_count += len(batch_appids)
        if on_progress:
            try:
                on_progress(processed_count, len(appid_list))
            except Exception:
                pass

    success_count = len(all_results)
    failure_count = len(failed_appids)

    logger.info(f"Batched fetch: {success_count} succeeded, {failure_count} failed")

    if failure_count > 0:
        logger.debug(f"Failed appids: {failed_appids}")
    return all_results


def get_manifest_id(
    appid,
    depot_id=None,
    use_cache=True,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
):
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Steam depot metadata lookup")
        if not use_cache:
            # Force a refresh by clearing any existing cache for this app
            db = DatabaseManager()
            db.clear_app_info(appid)

        app_data = get_depot_info_from_api(
            appid, **_proxy_kwargs(proxy_url, require_proxy)
        )
        if not app_data:
            return {
                "success": False,
                "manifest_id": None,
                "depot_id": depot_id,
                "error": "Failed to fetch app data",
            }

        depots = app_data.get("depots", {})
        if not depots:
            return {
                "success": False,
                "manifest_id": None,
                "depot_id": depot_id,
                "error": "No depots found for this app",
            }

        # Use specified depot or first depot
        if depot_id:
            if str(depot_id) not in depots:
                return {
                    "success": False,
                    "manifest_id": None,
                    "depot_id": depot_id,
                    "error": f"Depot {depot_id} not found",
                }
            target_depot_id = str(depot_id)
        else:
            target_depot_id = list(depots.keys())[0]

        depot_info = depots.get(target_depot_id, {})
        manifest_id = depot_info.get("manifest_id")

        if not manifest_id:
            # If manifest_id is missing from cached data, try force refresh
            if use_cache:
                logger.debug(
                    f"Manifest ID not found in cached data for {appid}, trying force refresh"
                )
                return get_manifest_id(
                    appid, depot_id, use_cache=False,
                    **_proxy_kwargs(proxy_url, require_proxy),
                )

            return {
                "success": False,
                "manifest_id": None,
                "depot_id": target_depot_id,
                "error": "No manifest ID found",
            }

        return {
            "success": True,
            "manifest_id": manifest_id,
            "depot_id": target_depot_id,
            "error": None,
        }

    except Exception as e:
        logger.error(f"Error fetching manifest for {appid}: {e}")
        return {
            "success": False,
            "manifest_id": None,
            "depot_id": depot_id,
            "error": f"Unexpected error: {str(e)}",
        }


_branch_cache = {}

def get_app_branches(
    appid: str,
    access_token: str = None,
    force_refresh: bool = False,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> dict:
    """
    Query Steam PICS for available open branches for an AppID.
    If force_refresh=False, returns cached branch info from DB or memory instantly.
    Under an explicit ``proxy_url`` the live CM/PICS tier is skipped (shared
    client, unproxyable per-request) and branches come from the SteamCMD
    HTTP API via that proxy; under ``require_proxy`` without a proxy no
    network tier runs and the DB/empty fallback answers.
    """
    # Normalise so int and str callers share one cache entry (clear_branch_cache
    # evicts by str(appid)).
    appid = str(appid)
    try:
        # Normalize inside the try: a refused route lands in the DB-cache
        # fallback below without any network tier running.
        proxy_url = _normalize_route(proxy_url, require_proxy, "Steam branch lookup")
        if not force_refresh:
            if appid in _branch_cache:
                return _branch_cache[appid]

            info = get_depot_info_from_api(
                appid, access_token, **_proxy_kwargs(proxy_url, require_proxy)
            )
            cached_branches = info.get("branches") if info else None
            if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
                _branch_cache[appid] = cached_branches
                return cached_branches

            if info and info.get("buildid"):
                fallback_b = {"public": {"buildid": str(info.get("buildid"))}}
                _branch_cache[appid] = fallback_b
                return fallback_b

        from utils.settings import get_settings
        settings = get_settings()
        update_provider = settings.value("update_check_api_provider", "auto", type=str)
        branches = {}

        if proxy_url or require_proxy:
            # Explicit route: SteamCMD HTTP only, never the shared CM client.
            try:
                cmd_info = fetch_steamcmd_info(
                    appid, proxy_url=proxy_url, require_proxy=require_proxy
                )
                branches = cmd_info.get("branches", {}) if cmd_info else {}
            except Exception as cmd_err:
                logger.debug(f"SteamCMD branch fetch error for {appid}: {_redact(cmd_err, proxy_url)}")
                branches = {}
        elif update_provider in ("auto", "steampics"):
            # 1. Primary: live steam.client PICS (Valve Direct, authoritative)
            logger.debug(f"Fetching branches for AppID {appid} via live Steam PICS...")
            try:
                data = _fetch_with_steam_client(appid, access_token)
                branches = data.get("branches", {}) if data else {}
                if not branches and data:
                    bid = data.get("buildid", "")
                    if bid:
                        branches = {"public": {"buildid": str(bid)}}
            except Exception as pics_err:
                logger.debug(f"PICS branch fetch error for {appid}: {_redact(pics_err, proxy_url)}")
                branches = {}

            # Smooth and silent fallback to SteamCMD if PICS returned nothing
            if not branches:
                logger.debug(f"Steam PICS returned no branches for AppID {appid}. Silently falling back to SteamCMD REST API...")
                try:
                    cmd_info = fetch_steamcmd_info(appid)
                    branches = cmd_info.get("branches", {}) if cmd_info else {}
                except Exception as cmd_err:
                    logger.debug(f"SteamCMD branch fetch error for {appid}: {_redact(cmd_err, proxy_url)}")
                    branches = {}
        else:
            # 1. Primary: SteamCMD REST API (fast 0.2s HTTP call)
            cmd_info = fetch_steamcmd_info(appid)
            branches = cmd_info.get("branches", {}) if cmd_info else {}

            if not branches:
                # 2. Fallback to steam.client PICS
                logger.debug(f"SteamCMD API returned no branches for AppID {appid}. Silently falling back to steam.client PICS...")
                try:
                    data = _fetch_with_steam_client(appid, access_token)
                    branches = data.get("branches", {}) if data else {}
                    if not branches and data:
                        bid = data.get("buildid", "")
                        if bid:
                            branches = {"public": {"buildid": str(bid)}}
                except Exception as pics_err:
                    logger.debug(f"PICS branch fallback error for {appid}: {_redact(pics_err, proxy_url)}")
                    branches = {}

        if branches:
            db = DatabaseManager()
            db.upsert_app_info(appid, {"branches": branches})
            # Cache only positive results: caching {} after every provider
            # failed would pin the app to "no branches" for the whole process.
            _branch_cache[appid] = branches
        return branches
    except BaseException as e:
        logger.error(f"Failed to fetch branches for AppID {appid}: {e}")
        # Try DB fallback if live query fails
        try:
            db = DatabaseManager()
            info = db.get_app_info(appid, bypass_expiration=True)
            cached_branches = info.get("branches") if info else None
            if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
                logger.info(f"Fell back to cached DB branches for AppID {appid} after live fetch failure")
                _branch_cache[appid] = cached_branches
                return cached_branches
        except Exception as db_err:
            logger.debug(f"DB fallback failed for AppID {appid}: {db_err}")
        return {"public": {"buildid": ""}}


def clear_branch_cache(appid: str = None) -> None:
    """Clear in-memory and database branch cache for a specific app or all apps."""
    global _branch_cache
    if appid:
        _branch_cache.pop(str(appid), None)
        try:
            db = DatabaseManager()
            db.clear_app_info(str(appid))
        except Exception:
            pass
    else:
        _branch_cache.clear()
        try:
            db = DatabaseManager()
            db.clear_all_branches()
        except Exception:
            pass

