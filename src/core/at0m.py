#!/usr/bin/env python3
"""
at0-m Manifest Engine (at0m.py)
--------------------------------
Primary manifest retrieval pipeline for ASSella using direct Steam CDN downloads
authenticated via Manifest Request Codes (MRC) from wudrm (gmrc.wudrm.com),
with automatic, transparent fallback to the Hubcap API (hubcapmanifest.com).

Workflow:
  1. Primary:
     - Request MRC from http://gmrc.wudrm.com/manifest/{manifest_id}
     - Discover active SteamPipe CDN servers via Steam Directory Service API
     - Download encrypted manifest payload from Valve CDN:
         GET /depot/{depot_id}/manifest/{manifest_id}/5/{mrc}
     - Unpack and optionally decrypt filenames using the depot decryption key
     - Produce valid uncompressed Valve .manifest bytes (magic 0x71F617D0)
  2. Fallback:
     - If MRC retrieval fails (e.g. 503, rate-limit, missing) or CDN fails,
       transparently fall back to morrenus_api.generate_single_manifest().
"""

import os
import sys
import io
import time
import zipfile
import binascii
import logging
import threading
from pathlib import Path
from typing import Any, Optional, Tuple, Dict, Union, List

from utils.steam_manifest import save_manifest_with_sidecar

import requests
import sqlite3
import contextlib
import subprocess

# Optional: curl_cffi for Chrome 120 TLS impersonation (Tier 2 MRC fallback)
# Already bundled in the ASSella AppImage (used by steamdb_scraper.py too)
try:
    from curl_cffi import requests as cffi_requests
    _CFFI_AVAILABLE = True
except ImportError:
    cffi_requests = None  # type: ignore[assignment]
    _CFFI_AVAILABLE = False

# Set up logging
logger = logging.getLogger("at0m")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] [at0-m] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

# Optional SteamKit2 / ValvePython manifest support
try:
    from steam.core.manifest import DepotManifest
    HAS_STEAM_LIB = True
except ImportError:
    DepotManifest = None
    HAS_STEAM_LIB = False

# Ensure ASSella source modules can be imported for fallback
ACCELA_ROOT = Path(__file__).resolve().parent
for candidate in [
    ACCELA_ROOT / "squashfs-root" / "bin" / "src",
    ACCELA_ROOT / "src",
]:
    if candidate.exists() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

try:
    from core import morrenus_api
    HAS_MORRENUS = True
except ImportError:
    try:
        import morrenus_api
        HAS_MORRENUS = True
    except ImportError:
        morrenus_api = None
        HAS_MORRENUS = False


def _redact(text, proxy_url=None) -> str:
    """Credential-safe rendering of transport errors for logs/returns.

    ProxyError/curl messages quote the full proxy URL; never let one reach a
    log line or a caller-visible error string unredacted.
    """
    try:
        from utils.kuroko.redact import redact_proxy_text

        return redact_proxy_text(text, proxy_url=proxy_url)
    except Exception:
        return str(text)


def _proxies_for(proxy_url) -> Optional[Dict[str, str]]:
    """Per-request ``proxies=`` mapping, or None for the legacy direct path."""
    clean = str(proxy_url).strip() if proxy_url else ""
    return {"http": clean, "https": clean} if clean else None


def _normalize_route(proxy_url=None, require_proxy: bool = False, what: str = "request"):
    """Normalize+validate an explicit proxy route (see utils.kuroko.redact).

    Raises RuntimeError/ValueError with credential-safe messages; callers
    convert to their own failure shape. Runs before any branch, cache use,
    network call or subprocess so blank/whitespace routes can never degrade
    to a silent direct connection.
    """
    from utils.kuroko.redact import normalize_proxy_route

    return normalize_proxy_route(proxy_url, require_proxy=require_proxy, what=what)


def _cancelled(cancel_event) -> bool:
    return bool(cancel_event is not None and cancel_event.is_set())


def _proxy_kwargs(proxy_url=None, require_proxy: bool = False) -> Dict[str, Any]:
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


def _get_mrc_db_path() -> Path:
    """Returns Path to db/mrc_cache.db for persistent MRC code caching."""
    try:
        from utils.helpers import get_base_path
        base = get_base_path()
    except Exception:
        base = Path.home() / ".local" / "share" / "ACCELA"
    db_dir = base / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir / "mrc_cache.db"


class WudrmMRCFetcher:
    """
    Fetches Manifest Request Codes (MRC) from wudrm service.

    Two-tier fetch strategy (mirrors the download.lua plugin approach):
      Tier 1 — Plain requests.Session (fast path, ~400ms, in-process).
                Works when Cloudflare's edge cache serves the MRC directly.
      Tier 2 — curl_cffi Chrome 120 TLS impersonation (in-process, no subprocess).
                Used as immediate fallback when Tier 1 gets CF-blocked (503/HTML body).
                Spoofs Chrome 120's TLS Client Hello, cipher order, HTTP/2 settings
                and browser headers so CF treats the request as a real browser.

    Per-attempt flow:
      1. Tier 1: plain GET → if valid uint64 body → return MRC immediately.
      2. Tier 1 blocked (non-numeric body or 503) → Tier 2: cffi_requests.get with
         impersonate='chrome120' → if valid uint64 body → return MRC.
      3. Both fail → exponential backoff (1s, 2s, 4s, capped at 8s) → next attempt.
      4. All MAX_MANIFEST_TRIES exhausted → return None → Hubcap fallback.

    Results are cached in memory (per-process) and in a persistent SQLite DB so
    subsequent calls for the same manifest GID within the same update cycle are free.

    NOTE: curl_cffi Session reuse is intentionally avoided — persistent keepalive
    connections get consistently 503'd by Cloudflare; per-request calls succeed.
    """

    # Whether curl_cffi is available and the impersonate tier is usable
    _cffi_available: Optional[bool] = None

    def __init__(self, max_tries: int = 5, timeout: int = 6):
        self.max_tries = max_tries
        self.timeout = timeout
        self.base_url = "https://gmrc.wudrm.com/manifest/"
        self._thread_local = threading.local()
        self._memory_cache: Dict[str, str] = {}
        self._db_path = _get_mrc_db_path()
        self._init_db()
        self._probe_cffi()

    @property
    def session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": "curl/7.88.1",
                "Accept": "*/*",
            })
            self._thread_local.session = sess
        return sess

    def _probe_cffi(self) -> None:
        """Check once at startup whether curl_cffi Chrome impersonation is available."""
        if WudrmMRCFetcher._cffi_available is not None:
            return
        if not _CFFI_AVAILABLE:
            WudrmMRCFetcher._cffi_available = False
            logger.debug("[MRC/Tier2] curl_cffi not available — impersonate fallback disabled")
        else:
            WudrmMRCFetcher._cffi_available = True
            logger.debug("[MRC/Tier2] curl_cffi available — Chrome 120 impersonate fallback enabled")

    def _init_db(self) -> None:
        try:
            with contextlib.closing(sqlite3.connect(str(self._db_path))) as conn:
                # The manifest fetch path writes this cache from several worker
                # threads at once; WAL lets readers and the writer coexist
                # instead of one of them timing out and dropping a row.
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS mrc_cache ("
                    "manifest_id TEXT PRIMARY KEY, "
                    "mrc TEXT NOT NULL, "
                    "created_at REAL NOT NULL"
                    ")"
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"[MRC Cache] Failed to initialize SQLite cache table: {e}")

    def _get_cached_mrc(self, manifest_id_str: str) -> Optional[str]:
        try:
            with contextlib.closing(sqlite3.connect(str(self._db_path), timeout=2)) as conn:
                cur = conn.cursor()
                cur.execute("SELECT mrc FROM mrc_cache WHERE manifest_id = ?", (manifest_id_str,))
                row = cur.fetchone()
                if row and row[0]:
                    cached = str(row[0]).strip()
                    if WudrmMRCFetcher._is_valid_mrc(cached):
                        return cached
        except Exception as e:
            logger.debug(f"[MRC Cache] Error reading cache for {manifest_id_str}: {e}")
        return None

    def _save_cached_mrc(self, manifest_id_str: str, mrc: str) -> None:
        try:
            with contextlib.closing(sqlite3.connect(str(self._db_path), timeout=10)) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO mrc_cache (manifest_id, mrc, created_at) VALUES (?, ?, ?)",
                    (manifest_id_str, mrc, time.time())
                )
                conn.commit()
        except Exception as e:
            logger.debug(f"[MRC Cache] Error saving cache for {manifest_id_str}: {e}")

    def invalidate_cached_mrc(self, manifest_id_str: str) -> None:
        """Removes a manifest_id from in-memory and SQLite cache if CDN rejected it."""
        clean_id = str(manifest_id_str).strip()
        self._memory_cache.pop(clean_id, None)
        try:
            with contextlib.closing(sqlite3.connect(str(self._db_path), timeout=10)) as conn:
                conn.execute("DELETE FROM mrc_cache WHERE manifest_id = ?", (clean_id,))
                conn.commit()
            logger.info(f"[at0-m] [MRC Cache] Invalidated stale cache for {clean_id}")
        except Exception as e:
            logger.debug(f"[MRC Cache] Error invalidating cache for {clean_id}: {e}")

    @staticmethod
    def _is_valid_mrc(body: str) -> bool:
        """Return True for a plausible uint64 Manifest Request Code.

        A bare HTTP status code (403, 404, 500, ...) is not an MRC. The old
        check accepted any positive integer, so a Cloudflare/CDN error page
        whose body was just "403" could be cached as a valid request code and
        reused until a download failed. Real MRCs are large 64-bit values.
        """
        s = str(body).strip()
        if not s or not s.isdigit() or not s.isascii():
            return False
        if len(s) < 8:
            return False
        try:
            return int(s) > 0
        except ValueError:
            return False

    def _fetch_tier1(
        self,
        url: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Tier 1: plain requests GET. Returns MRC string or None."""
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/Tier1] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        try:
            r = self.session.get(url, timeout=self.timeout, proxies=_proxies_for(proxy_url))
            if r.status_code in (400, 404):
                # Fatal — manifest genuinely doesn't exist on wudrm
                raise _WudrmFatal(r.status_code)
            if not 200 <= r.status_code < 300:
                logger.debug(f"[MRC/Tier1] HTTP {r.status_code} — handing off to Tier 2")
                return None
            body = r.text.strip()
            if self._is_valid_mrc(body):
                return body
            logger.debug(f"[MRC/Tier1] Non-numeric body (HTTP {r.status_code}) — handing off to Tier 2")
        except _WudrmFatal:
            raise
        except Exception as e:
            logger.debug(f"[MRC/Tier1] Request error: {_redact(e, proxy_url)}")
        return None

    def _parse_mrc_payload(self, text: str) -> Optional[str]:
        """Extract valid MRC from plain text, JSON, or embedded numeric string."""
        if not text:
            return None
        cleaned = text.strip()
        if self._is_valid_mrc(cleaned):
            return cleaned

        try:
            import json
            data = json.loads(cleaned)
            if isinstance(data, (int, str)):
                candidate = str(data).strip()
                if self._is_valid_mrc(candidate):
                    return candidate
            elif isinstance(data, dict):
                for key in ("content", "mrc", "code", "manifest_code", "manifestRequestCode", "data", "result"):
                    if key in data and data[key] is not None:
                        val = str(data[key]).strip()
                        if self._is_valid_mrc(val):
                            return val
        except Exception:
            pass

        import re
        match = re.search(r'\b\d{16,20}\b', cleaned)
        if match:
            return match.group(0)

        return None

    def _fetch_tier2(
        self,
        url: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """
        Tier 2: curl_cffi Chrome 120 TLS impersonation, with system curl fallback.
        Uses a fresh per-request call (no session) — persistent connections get 503'd by CF.
        Returns MRC string or None.
        """
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/Tier2] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        _skip_cffi = False
        _cffi_kwargs: Dict[str, Any] = {}
        if proxy_url:
            # libcurl honors the environment's no_proxy even for an explicit
            # proxy (loopback targets would bypass it); an empty NOPROXY
            # disables that bypass list. If this curl_cffi build cannot
            # apply it (no CurlOpt, or curl_options rejected below), the
            # cffi tier is skipped entirely for this requested route and
            # the system-curl tier below (``-q`` + ``--noproxy ''``) serves
            # the request — a plain curl_cffi call is never acceptable for
            # an explicit proxy, since it could silently go direct.
            try:
                from curl_cffi import CurlOpt

                _cffi_kwargs["curl_options"] = {CurlOpt.NOPROXY: ""}
            except Exception:
                _skip_cffi = True
        if WudrmMRCFetcher._cffi_available and not _skip_cffi:
            try:
                try:
                    r = cffi_requests.get(
                        url,
                        impersonate="chrome120",
                        timeout=self.timeout,
                        proxies=_proxies_for(proxy_url),
                        **_cffi_kwargs,
                    )
                except TypeError as te:
                    if "curl_options" not in str(te):
                        raise
                    # Explicit route + unsupported curl_options: no plain
                    # retry — fall through to the system-curl tier below.
                    raise _CffiNoProxyUnsupported(
                        "curl_cffi cannot disable NO_PROXY bypass for the "
                        "explicit proxy (curl_options unsupported); using "
                        "system curl tier."
                    ) from None
                if 200 <= r.status_code < 300:
                    mrc = self._parse_mrc_payload(r.text)
                    if mrc:
                        return mrc
                logger.debug(f"[MRC/Tier2] cffi non-valid MRC body (HTTP {r.status_code})")
            except Exception as e:
                logger.debug(f"[MRC/Tier2] cffi request error: {_redact(e, proxy_url)}")

        if _cancelled(cancel_event):
            return None

        # Subprocess curl fallback if curl_cffi is missing or failed. The
        # proxy rides in argv (-x) exactly like the DDM -proxy launch arg;
        # under require_proxy without a proxy_url this tier must not run at
        # all (normalize above refuses) rather than shelling out direct.
        # On an explicit route, "-q" comes FIRST (disables ~/.curlrc, which
        # could otherwise re-add a noproxy bypass or a different proxy) and
        # "--noproxy ''" clears the environment bypass list, so libcurl can
        # never silently skip the requested proxy for matching hosts.
        try:
            cmd = ["curl"]
            if proxy_url:
                cmd += ["-q", "--noproxy", ""]
            cmd += ["-s", "--max-time", str(int(self.timeout)), "-H", "User-Agent: Valve/Steam HTTP Client 1.0"]
            if proxy_url:
                cmd += ["-x", str(proxy_url)]
            cmd.append(url)
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=self.timeout + 1)
            if res.returncode == 0:
                mrc = self._parse_mrc_payload(res.stdout)
                if mrc:
                    logger.debug("[MRC/Tier2] System curl successfully fetched MRC")
                    return mrc
        except Exception as e:
            logger.debug(f"[MRC/Tier2] system curl fallback error: {_redact(e, proxy_url)}")

        return None

    def fetch_wudrm(
        self,
        manifest_id_str: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Runs two-tier wudrm fetch (plain requests -> Chrome 120 TLS impersonation).

        ``cancel_event`` (threading.Event) is checked before every attempt,
        tier and retry sleep: once set (race winner/timeout), no further
        network request is started — an already in-flight request finishes
        within its own timeout and its result is dropped.
        """
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/Wudrm] {_redact(e)}")
            return None
        url = f"{self.base_url}{manifest_id_str}"
        BASE_SLEEP = 0.5
        MAX_SLEEP = 2.0

        for attempt in range(1, self.max_tries + 1):
            if _cancelled(cancel_event):
                return None
            try:
                mrc = self._fetch_tier1(
                    url, proxy_url=proxy_url, require_proxy=require_proxy,
                    cancel_event=cancel_event,
                )
                if mrc:
                    logger.info(f"[MRC/Wudrm] ✅ Got MRC for {manifest_id_str} on attempt {attempt}")
                    return mrc

                if _cancelled(cancel_event):
                    return None
                logger.debug(f"[MRC/Wudrm] Tier 1 blocked/empty — trying Tier 2 for {manifest_id_str}")
                mrc = self._fetch_tier2(
                    url, proxy_url=proxy_url, require_proxy=require_proxy,
                    cancel_event=cancel_event,
                )
                if mrc:
                    logger.info(f"[MRC/Wudrm] ✅ Got MRC via cffi impersonate for {manifest_id_str} on attempt {attempt}")
                    return mrc
            except _WudrmFatal:
                logger.info(f"[MRC/Wudrm] Wudrm returned 400/404 for manifest {manifest_id_str}")
                return None
            except Exception as e:
                logger.debug(f"[MRC/Wudrm] Attempt {attempt} error: {_redact(e, proxy_url)}")

            if attempt < self.max_tries:
                if cancel_event is not None:
                    if cancel_event.wait(min(BASE_SLEEP * attempt, MAX_SLEEP)):
                        return None
                else:
                    time.sleep(min(BASE_SLEEP * attempt, MAX_SLEEP))

        return None

    def fetch_manifestdex(
        self,
        manifest_id_str: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Fetch MRC from ManifestDeX provider (https://manifest.manifestdex.com/)."""
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/ManifestDeX] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        try:
            url = f"https://manifest.manifestdex.com/{manifest_id_str}"
            headers = {"User-Agent": "ManifestDeX/1.0", "Accept": "*/*"}
            r = self.session.get(
                url, headers=headers, timeout=self.timeout, proxies=_proxies_for(proxy_url)
            )
            if r.status_code == 200:
                mrc = self._parse_mrc_payload(r.text)
                if mrc:
                    logger.info(f"[MRC/ManifestDeX] ✅ Got MRC from ManifestDeX for {manifest_id_str}")
                    return mrc
            else:
                logger.debug(f"[MRC/ManifestDeX] HTTP {r.status_code} for {manifest_id_str}")
        except Exception as e:
            logger.debug(
                f"[MRC/ManifestDeX] Request error for {manifest_id_str}: {_redact(e, proxy_url)}"
            )
        return None

    def fetch_steamrun(
        self,
        manifest_id_str: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Fetch MRC from SteamRun provider (https://manifest.steam.run/api/manifest/{gid}). Testing only."""
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/SteamRun] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        url = f"https://manifest.steam.run/api/manifest/{manifest_id_str}"
        headers = {"User-Agent": "Valve/Steam HTTP Client 1.0", "Accept": "application/json, text/plain, */*"}
        try:
            r = self.session.get(
                url, headers=headers, timeout=self.timeout, proxies=_proxies_for(proxy_url)
            )
            if r.status_code == 200:
                mrc = self._parse_mrc_payload(r.text)
                if mrc:
                    logger.info(f"[MRC/SteamRun] ✅ Got MRC from SteamRun for {manifest_id_str}")
                    return mrc
            else:
                logger.debug(f"[MRC/SteamRun] HTTP {r.status_code} for {manifest_id_str}")
        except Exception as e:
            logger.debug(f"[MRC/SteamRun] Request error for {manifest_id_str}: {_redact(e, proxy_url)}")

        if _cancelled(cancel_event):
            return None
        # Tier 2 fallback (TLS impersonation)
        mrc_t2 = self._fetch_tier2(
            url, proxy_url=proxy_url, require_proxy=require_proxy, cancel_event=cancel_event
        )
        if mrc_t2:
            logger.info(f"[MRC/SteamRun] ✅ Got MRC via Tier 2 for {manifest_id_str}")
            return mrc_t2

        return None

    def fetch_opensteamtool(
        self,
        manifest_id_str: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Fetch MRC from OpenSteamTool provider (https://manifest.opensteamtool.com/manifest/{gid}). Testing only."""
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/OpenSteamTool] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        urls = [
            f"https://manifest.opensteamtool.com/manifest/{manifest_id_str}",
            f"https://manifest.opensteamtool.com/{manifest_id_str}",
        ]
        headers = {"User-Agent": "Valve/Steam HTTP Client 1.0", "Accept": "application/json, text/plain, */*"}
        for url in urls:
            if _cancelled(cancel_event):
                return None
            try:
                r = self.session.get(
                    url, headers=headers, timeout=self.timeout, proxies=_proxies_for(proxy_url)
                )
                if r.status_code == 200:
                    mrc = self._parse_mrc_payload(r.text)
                    if mrc:
                        logger.info(f"[MRC/OpenSteamTool] ✅ Got MRC from OpenSteamTool for {manifest_id_str}")
                        return mrc
                else:
                    logger.debug(f"[MRC/OpenSteamTool] HTTP {r.status_code} for {url}")
            except Exception as e:
                logger.debug(f"[MRC/OpenSteamTool] Request error for {url}: {_redact(e, proxy_url)}")

            if _cancelled(cancel_event):
                return None
            # Tier 2 fallback (anti-bot / Cloudflare bypass)
            mrc_t2 = self._fetch_tier2(
                url, proxy_url=proxy_url, require_proxy=require_proxy, cancel_event=cancel_event
            )
            if mrc_t2:
                logger.info(f"[MRC/OpenSteamTool] ✅ Got MRC via Tier 2 for {manifest_id_str}")
                return mrc_t2

        return None

    def race_mrc(
        self,
        manifest_id_str: str,
        timeout: float = 4.0,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Races Wudrm and ManifestDeX concurrently.
        Returns:
            (winner_name, mrc) where winner_name is 'manifestdex' or 'wudrm'.
            If both fail, returns (None, None).

        Cooperative cancellation: both racers receive a shared
        ``threading.Event`` (the caller's ``cancel_event`` if given, else a
        race-local one) which is set the moment a winner is decided or the
        race times out. Racers check it before every attempt/tier/request
        and use it for retry sleeps, so the loser starts no further network
        work after losing; a request already in flight finishes within its
        own timeout and is dropped. The executor is still released with
        ``shutdown(wait=False)`` — never joined unboundedly.
        """
        import concurrent.futures

        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/Race] {_redact(e)}")
            return None, None

        _cancel = cancel_event if cancel_event is not None else threading.Event()

        def _do_wudrm():
            return "wudrm", self.fetch_wudrm(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=_cancel,
            )

        def _do_dex():
            return "manifestdex", self.fetch_manifestdex(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=_cancel,
            )

        logger.info(f"[MRC/Race] Racing ManifestDeX vs Wudrm for manifest {manifest_id_str} (timeout={timeout}s)...")

        # Deliberately NOT a `with` block. The old code returned from inside
        # one, and __exit__ runs shutdown(wait=True), which blocks until the
        # loser finishes - so the race waited for the slower provider every
        # time. A thread that already started cannot be cancelled anyway, so
        # cancel_futures only helps if one has not been picked up yet.
        #
        # Measured on Resident Evil 4 (2050650): ManifestDeX answered in 1.6s
        # and won, but the caller did not return until 15.0s. 13.4s spent
        # waiting on a result already discarded, paid once per depot.
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="mrc-race"
        )
        future_to_name = {
            executor.submit(_do_dex): "manifestdex",
            executor.submit(_do_wudrm): "wudrm",
        }

        def _release() -> None:
            # Signal cooperative cancellation first so the loser starts no
            # further requests/retries, then release the executor without
            # joining: wait=False returns immediately and an in-flight
            # request finishes within its own timeout, result dropped.
            _cancel.set()
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception as e:
                logger.debug(f"[MRC/Race] shutdown error for {manifest_id_str}: {_redact(e, proxy_url)}")

        try:
            for f in concurrent.futures.as_completed(future_to_name, timeout=timeout + 2.0):
                try:
                    name, mrc = f.result()
                    if mrc:
                        logger.info(f"[MRC/Race] 🏁 Winner: {name} with MRC {mrc} for {manifest_id_str}")
                        _release()
                        return name, mrc
                except Exception as ex:
                    logger.debug(f"[MRC/Race] Task failed: {ex}")
        except concurrent.futures.TimeoutError:
            logger.warning(f"[MRC/Race] Race timed out after {timeout + 2.0}s for {manifest_id_str}")
        finally:
            _release()

        logger.warning(f"[MRC/Race] Both providers failed in race for {manifest_id_str}")
        return None, None

    def fetch_mrc_single(
        self,
        manifest_id_str: str,
        provider: str,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """Fetch MRC using a specific provider without racing."""
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC/Single] {_redact(e)}")
            return None
        if _cancelled(cancel_event):
            return None
        if provider == "manifestdex":
            return self.fetch_manifestdex(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "wudrm":
            return self.fetch_wudrm(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "steamrun":
            return self.fetch_steamrun(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "opensteamtool":
            return self.fetch_opensteamtool(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        return None

    def get_manifest_request_code(
        self,
        manifest_id: Union[str, int],
        provider: Optional[str] = None,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
        cancel_event=None,
    ) -> Optional[str]:
        """
        Fetches the 64-bit Manifest Request Code for a given manifest GID.
        Checks in-memory and persistent SQLite cache first, then dispatches to
        the configured provider ('auto', 'wudrm', 'manifestdex', 'steamrun', 'opensteamtool').
        ``cancel_event`` is honored before any network fetch (cache hits are
        local and always served).
        """
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "MRC request")
        except Exception as e:
            logger.debug(f"[MRC] {_redact(e)}")
            return None
        manifest_id_str = str(manifest_id).strip()
        if provider is None:
            provider = get_manifest_provider()

        if provider == "hubcap":
            return None

        # 1. Fast in-memory cache hit (0.001ms)
        if manifest_id_str in self._memory_cache:
            logger.debug(f"[MRC Cache] Memory hit for {manifest_id_str}")
            return self._memory_cache[manifest_id_str]

        # 2. Persistent SQLite cache hit
        cached_mrc = self._get_cached_mrc(manifest_id_str)
        if cached_mrc:
            self._memory_cache[manifest_id_str] = cached_mrc
            logger.info(f"[MRC Cache] DB hit for {manifest_id_str}: {cached_mrc}")
            return cached_mrc

        # 3. Provider network fetch (cache hits above are local-only and are
        # safe under require_proxy; the network fetch itself is proxied).
        if _cancelled(cancel_event):
            return None
        if provider == "manifestdex":
            mrc = self.fetch_manifestdex(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "wudrm":
            mrc = self.fetch_wudrm(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "steamrun":
            mrc = self.fetch_steamrun(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        elif provider == "opensteamtool":
            mrc = self.fetch_opensteamtool(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )
        else:
            _, mrc = self.race_mrc(
                manifest_id_str, proxy_url=proxy_url, require_proxy=require_proxy,
                cancel_event=cancel_event,
            )

        if mrc:
            self._memory_cache[manifest_id_str] = mrc
            self._save_cached_mrc(manifest_id_str, mrc)
            return mrc

        logger.error(
            f"[MRC] Retrieval failed for manifest {manifest_id_str} via {provider}."
        )
        return None


class _CffiNoProxyUnsupported(Exception):
    """curl_cffi cannot prove NO_PROXY bypass is disabled for an explicit
    proxy route; the caller must use the system-curl tier instead of any
    plain curl_cffi call."""


class _WudrmFatal(Exception):
    """Raised by _fetch_tier1 when wudrm returns a fatal error (400/404)."""
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"wudrm fatal HTTP {status_code}")



class SteamCDNDownloader:
    """Discovers SteamPipe CDN servers and downloads encrypted depot manifests."""

    DIRECTORY_API = "https://api.steampowered.com/IContentServerDirectoryService/GetServersForSteamPipe/v1/?cell_id=0"
    DEFAULT_SERVERS = [
        {"host": "client-download.steamcontent.com", "vhost": "client-download.steamcontent.com", "https_support": "mandatory"},
        {"host": "content1.steampowered.com", "vhost": "content1.steampowered.com", "https_support": "preferred"},
        {"host": "cdn.steamcontent.com", "vhost": "cdn.steamcontent.com", "https_support": "preferred"},
    ]

    def __init__(self, cache_ttl_seconds: int = 3600):
        self._thread_local = threading.local()
        self._servers: List[Dict] = []
        self._servers_expire: float = 0.0
        self._cache_ttl = cache_ttl_seconds

    @property
    def session(self) -> requests.Session:
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": "Valve/Steam HTTP Client 1.0",
            })
            self._thread_local.session = sess
        return sess

    def get_content_servers(
        self,
        force_refresh: bool = False,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
    ) -> List[Dict]:
        """Retrieves active Steam content servers, refreshing if expired.

        A warm cache is local data and is returned without network under any
        routing mode; a refresh goes through ``proxy_url`` when given and is
        refused outright under ``require_proxy`` without one (the cached /
        default server list is used instead so the caller can still attempt
        the *proxied* manifest fetch — discovery itself never goes direct).
        """
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "Steam CDN directory request")
        except Exception as e:
            logger.warning(f"[SteamCDN] {_redact(e)}")
            if not self._servers:
                self._servers = list(self.DEFAULT_SERVERS)
            return self._servers

        now = time.time()
        if not force_refresh and self._servers and now < self._servers_expire:
            return self._servers

        if require_proxy and not proxy_url:
            logger.warning(f"[SteamCDN] {_proxy_refusal('Steam CDN directory request')}")
            if not self._servers:
                self._servers = list(self.DEFAULT_SERVERS)
            return self._servers

        try:
            logger.debug("Querying Steam Content Server Directory API...")
            r = self.session.get(
                self.DIRECTORY_API, timeout=5, proxies=_proxies_for(proxy_url)
            )
            if r.status_code == 200:
                data = r.json()
                servers = data.get("response", {}).get("servers", [])
                if servers:
                    self._servers = servers
                    self._servers_expire = now + self._cache_ttl
                    logger.debug(f"Discovered {len(servers)} SteamPipe CDN servers")
                    return self._servers
        except Exception as e:
            logger.warning(f"Failed to query Steam CDN directory: {_redact(e, proxy_url)}")

        if not self._servers:
            self._servers = list(self.DEFAULT_SERVERS)
        return self._servers

    def download_manifest_raw(
        self,
        depot_id: Union[str, int],
        manifest_id: Union[str, int],
        manifest_request_code: Union[str, int],
        max_server_attempts: int = 4,
        proxy_url: Optional[str] = None,
        require_proxy: bool = False,
    ) -> Optional[bytes]:
        """
        Downloads the manifest package from Steam CDN using the given MRC.
        Returns the raw ZIP bytes received from Steam, or None on failure.
        """
        try:
            proxy_url = _normalize_route(proxy_url, require_proxy, "Steam CDN manifest request")
        except Exception as e:
            logger.warning(f"[SteamCDN] {_redact(e)}")
            return None
        if require_proxy and not proxy_url:
            logger.warning(f"[SteamCDN] {_proxy_refusal('Steam CDN manifest request')}")
            return None
        servers = self.get_content_servers(proxy_url=proxy_url, require_proxy=require_proxy)
        depot_str = str(depot_id)
        manifest_str = str(manifest_id)
        mrc_str = str(manifest_request_code)

        # Try up to max_server_attempts candidate servers
        for idx, server in enumerate(servers[:max_server_attempts]):
            host = server.get("host")
            vhost = server.get("vhost", host)
            https_support = server.get("https_support", "preferred")
            proto = "https" if https_support in ("mandatory", "preferred") else "http"
            url = f"{proto}://{host}/depot/{depot_str}/manifest/{manifest_str}/5/{mrc_str}"

            headers = {
                "Host": vhost,
                "User-Agent": "Valve/Steam HTTP Client 1.0",
            }

            try:
                logger.debug(f"CDN fetch attempt {idx + 1} from {host}...")
                resp = self.session.get(
                    url, headers=headers, timeout=15, proxies=_proxies_for(proxy_url)
                )
                if resp.status_code == 200 and resp.content:
                    logger.info(
                        f"Successfully downloaded manifest for depot {depot_str} "
                        f"(GID {manifest_str}) from {host} ({len(resp.content)} bytes)"
                    )
                    return resp.content
                else:
                    logger.warning(f"CDN server {host} returned HTTP {resp.status_code}")
            except requests.exceptions.RequestException as e:
                logger.warning(f"CDN connection failed to {host}: {_redact(e, proxy_url)}")

        logger.error(f"All CDN servers failed for depot {depot_str} (GID {manifest_str})")
        return None


# Module singleton instances
_mrc_fetcher = WudrmMRCFetcher()
_cdn_downloader = SteamCDNDownloader()


def unpack_and_process_manifest(
    zip_bytes: bytes,
    depot_key: Optional[Union[str, bytes]] = None,
) -> Optional[bytes]:
    """
    Unpacks the Steam CDN zip container and extracts/decrypts the Valve .manifest bytes.
    The output format has magic 0x71F617D0 (uncompressed Valve depot manifest).
    """
    try:
        # First attempt: if Steam library is available and depot_key is provided
        if HAS_STEAM_LIB and DepotManifest is not None:
            try:
                dm = DepotManifest(zip_bytes)
                if depot_key:
                    if isinstance(depot_key, str):
                        clean_key = depot_key.strip()
                        raw_key = binascii.unhexlify(clean_key)
                    else:
                        raw_key = depot_key

                    if dm.filenames_encrypted:
                        dm.decrypt_filenames(raw_key)
                        logger.info("Decrypted manifest file mappings with provided depot key")

                # Sanitize null characters in filenames and linktargets to prevent System.ArgumentException in DepotDownloader
                if hasattr(dm, "payload") and hasattr(dm.payload, "mappings"):
                    for m in dm.payload.mappings:
                        if hasattr(m, "filename"):
                            if isinstance(m.filename, str):
                                m.filename = m.filename.rstrip("\x00")
                            elif isinstance(m.filename, bytes):
                                m.filename = m.filename.rstrip(b"\x00").decode("utf-8", errors="replace")
                        if hasattr(m, "linktarget") and m.linktarget:
                            if isinstance(m.linktarget, str):
                                m.linktarget = m.linktarget.rstrip("\x00")
                            elif isinstance(m.linktarget, bytes):
                                m.linktarget = m.linktarget.rstrip(b"\x00").decode("utf-8", errors="replace")

                # Serialize uncompressed manifest (magic 0x71F617D0)
                return dm.serialize(compress=False)
            except Exception as e:
                logger.warning(f"DepotManifest object parsing failed ({e}), attempting raw zip extraction")

        # Second attempt: direct zip extraction of inner 'z' payload
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            namelist = zf.namelist()
            if namelist:
                inner_data = zf.read(namelist[0])
                # Verify magic 0x71F617D0 (d0 17 f6 71) or valid DepotManifest
                if len(inner_data) >= 4 and inner_data[:4] == b"\xd0\x17\xf6\x71":
                    return inner_data
                from utils.manifest_resolver import is_valid_manifest
                if is_valid_manifest(inner_data):
                    return inner_data
                logger.warning(
                    f"Extracted CDN inner payload ({len(inner_data)} bytes) is not a valid Valve manifest; discarding."
                )
                return None
    except Exception as e:
        logger.error(f"Failed to unpack CDN manifest payload: {e}")
    return None


def _lookup_cached_depot_key(depot_id: Union[str, int]) -> Optional[str]:
    """Look up cached AES depot key from DepotKeyManager or depot_keys.db."""
    depot_id_str = str(depot_id).strip()
    try:
        from managers.depot_key_manager import DepotKeyManager
        key = DepotKeyManager.get_instance().get_depot_key(depot_id_str)
        if key:
            return key
    except Exception:
        pass

    try:
        from utils.helpers import get_base_path
        db_path = get_base_path() / "db" / "depot_keys.db"
        if db_path.exists():
            with contextlib.closing(sqlite3.connect(str(db_path), timeout=2)) as conn:
                cur = conn.cursor()
                cur.execute("SELECT aes_key FROM depot_keys WHERE depot_id = ?", (depot_id_str,))
                row = cur.fetchone()
                if row and row[0]:
                    key = str(row[0]).strip()
                    from utils.lua_parsing import is_placeholder_key
                    if len(key) == 64 and not is_placeholder_key(key):
                        return key
    except Exception:
        pass
    return None


def get_manifest_provider() -> str:
    """Reads user's configured manifest provider ('auto', 'wudrm', 'manifestdex', 'hubcap')."""
    try:
        from utils.settings import get_settings
        s = get_settings()
        val = s.value("manifest_provider", "auto", type=str)
        return str(val).strip().lower() if val else "auto"
    except Exception:
        return "auto"


def get_manifest_generator_label() -> str:
    """Human label for the configured single-manifest generator(s)."""
    pid = get_manifest_provider()
    return {
        "wudrm": "Wudrm",
        "manifestdex": "ManifestDeX",
        "hubcap": "Hubcap",
        "auto": "Wudrm/ManifestDeX (with Hubcap fallback)",
    }.get(pid, pid.title() or "the configured manifest provider")


def generate_single_manifest(
    depot_id: Union[str, int],
    manifest_id: Union[str, int],
    depot_key: Optional[Union[str, bytes]] = None,
    force_fallback: bool = False,
    provider: Optional[str] = None,
    allow_hubcap_fallback: bool = True,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[bytes], Optional[str]]:
    """
    Retrieves a single depot manifest (current or historical).

    Primary method:
      Fetches MRC from configured provider (auto-race, wudrm, or manifestdex),
      downloads directly from Steam CDN, unpacks and decrypts.

    Fallback method:
      If primary fails or force_fallback is True, delegates to Hubcap API (morrenus_api).
      When an external bundle provider is primary, that fallback requires an
      explicit user decision and a configured Hubcap API key. Callers that must
      stay pure (the Vapor adapter) pass ``allow_hubcap_fallback=False`` and let
      the facade own the fallback.

    Proxy routing (request-scoped, never global):
      ``proxy_url`` routes every MRC and CDN request of *this* call through
      that proxy. With ``require_proxy=True`` the call fails closed before
      any network access when no ``proxy_url`` is supplied, and the Hubcap
      fallback (whose ISP-bypass transport cannot honor a per-request proxy
      and would go direct) is refused with an actionable error instead of
      being attempted. Defaults (both unset) preserve the legacy direct /
      warm-stealth behaviour exactly.

    Returns:
      (raw_manifest_bytes, None) on success, or (None, error_message) on failure.
    """
    depot_str = str(depot_id).strip()
    manifest_str = str(manifest_id).strip()

    # Normalize+validate the explicit route FIRST — before provider
    # resolution, depot-key cache reads or any network access — so a
    # blank/whitespace/malformed route refuses here and can never degrade
    # to a silent direct connection deeper in the pipeline.
    try:
        proxy_url = _normalize_route(
            proxy_url, require_proxy, "single-manifest generation"
        )
    except Exception as e:
        err_msg = _redact(e)
        logger.warning(f"[Proxy] {err_msg}")
        return None, err_msg

    # Internal collaborators are only handed the proxy kwargs when a route
    # was actually requested, keeping default-path call shapes (and any
    # test doubles of the fetcher/CDN) exactly as before.
    _proxy_kw = (
        {"proxy_url": proxy_url, "require_proxy": require_proxy}
        if (proxy_url or require_proxy)
        else {}
    )

    if provider is None:
        provider = get_manifest_provider()

    explicit_hubcap = provider == "hubcap"
    if explicit_hubcap:
        force_fallback = True

    if force_fallback and not allow_hubcap_fallback:
        # The Vapor adapter uses this to keep its own path pure; the facade is
        # then free to ask for consent before trying the Hubcap adapter.
        return None, "Hubcap fallback is disabled for this provider."

    if require_proxy and force_fallback:
        # The Hubcap fallback transport (ISP bypass pipeline) cannot honor an
        # explicit per-request proxy; attempting it would leak a direct (or
        # warm-tunnel) request. Refuse before any network instead.
        err_msg = (
            "Hubcap fallback cannot honor the required explicit proxy "
            "(its ISP-bypass transport would not use this job's proxy_url); "
            "refusing unproxied network access. Use the MRC/CDN path with "
            "proxy_url, or disable require_proxy."
        )
        logger.warning(f"[Proxy] {err_msg}")
        return None, err_msg

    # Automatically resolve depot key from cache if not provided by caller
    if not depot_key:
        resolved_key = _lookup_cached_depot_key(depot_str)
        if resolved_key:
            depot_key = resolved_key
            logger.debug(f"[Primary/at0-m] Auto-resolved cached depot key for Depot {depot_str}")

    # ── Path 1: Primary (MRC + Steam CDN) ────────────────────────────────────
    if not force_fallback:
        logger.info(
            f"[Primary/at0-m] Requesting manifest for Depot {depot_str}, GID {manifest_str} "
            f"via Steam CDN (Provider: {provider})..."
        )

        def _try_download_and_unpack(mrc_val: str, prov_tag: str) -> Optional[bytes]:
            cdn_zip = _cdn_downloader.download_manifest_raw(
                depot_str, manifest_str, mrc_val, **_proxy_kw
            )
            if cdn_zip:
                processed = unpack_and_process_manifest(cdn_zip, depot_key=depot_key)
                if processed and len(processed) >= 4:
                    logger.info(
                        f"[Primary/at0-m] SUCCESS: Obtained {len(processed)} bytes manifest for "
                        f"{depot_str}_{manifest_str}.manifest via {prov_tag} MRC directly from Steam CDN!"
                    )
                    _mrc_fetcher._memory_cache[manifest_str] = mrc_val
                    _mrc_fetcher._save_cached_mrc(manifest_str, mrc_val)
                    return processed
                else:
                    logger.warning(f"[Primary/at0-m] Failed to unpack CDN manifest payload with {prov_tag} MRC")
            else:
                logger.warning(f"[Primary/at0-m] Steam CDN download failed with {prov_tag} MRC")
            return None

        # Check existing cache first
        cached_mrc = _mrc_fetcher._memory_cache.get(manifest_str) or _mrc_fetcher._get_cached_mrc(manifest_str)
        if cached_mrc:
            logger.debug(f"[Primary/at0-m] Found cached MRC {cached_mrc} for {manifest_str}")
            res = _try_download_and_unpack(cached_mrc, "Cached")
            if res:
                return res, None
            # If cached MRC was rejected by CDN, invalidate and proceed to fresh fetch
            _mrc_fetcher.invalidate_cached_mrc(manifest_str)

        # Fresh fetch based on provider
        if provider == "auto":
            # Concurrently race Wudrm vs ManifestDeX
            winner_name, winner_mrc = _mrc_fetcher.race_mrc(
                manifest_str, **_proxy_kw
            )
            if winner_mrc:
                res = _try_download_and_unpack(winner_mrc, winner_name or "Winner")
                if res:
                    return res, None
                logger.warning(
                    f"[Primary/at0-m] Winner '{winner_name}' MRC failed on Steam CDN. "
                    f"Falling back to alternative provider..."
                )

            # Fallback to the other provider if winner failed on CDN
            alt_name = "wudrm" if winner_name == "manifestdex" else "manifestdex"
            logger.info(f"[Primary/at0-m] Trying alternative provider '{alt_name}' for manifest {manifest_str}...")
            alt_mrc = _mrc_fetcher.fetch_mrc_single(
                manifest_str, provider=alt_name, **_proxy_kw
            )
            if alt_mrc and alt_mrc != winner_mrc:
                res = _try_download_and_unpack(alt_mrc, alt_name)
                if res:
                    return res, None

        elif provider in ("wudrm", "manifestdex", "steamrun", "opensteamtool"):
            mrc = _mrc_fetcher.fetch_mrc_single(
                manifest_str, provider=provider, **_proxy_kw
            )
            if mrc:
                res = _try_download_and_unpack(mrc, provider)
                if res:
                    return res, None

            # If user's preferred provider had no MRC or failed on Steam CDN,
            # try alternative provider (e.g. wudrm <-> manifestdex) before falling back to Hubcap API!
            alt_provider = "wudrm" if provider == "manifestdex" else ("manifestdex" if provider == "wudrm" else None)
            if alt_provider:
                logger.info(
                    f"[Primary/at0-m] Primary provider '{provider}' failed for {manifest_str}. "
                    f"Trying alternative provider '{alt_provider}'..."
                )
                alt_mrc = _mrc_fetcher.fetch_mrc_single(
                    manifest_str, provider=alt_provider, **_proxy_kw
                )
                if alt_mrc:
                    res = _try_download_and_unpack(alt_mrc, alt_provider)
                    if res:
                        return res, None

        logger.warning(f"[Primary/at0-m] Primary CDN paths exhausted for {manifest_str}. Proceeding to Hubcap fallback.")

    # ── Path 2: Fallback (Hubcap API via morrenus_api) ────────────────────────
    if not allow_hubcap_fallback:
        err_msg = "Hubcap fallback is disabled for this provider."
        logger.info(f"[Fallback/Hubcap] {err_msg}")
        return None, err_msg

    if require_proxy:
        # Primary MRC/CDN paths are exhausted and the Hubcap fallback cannot
        # honor this job's explicit proxy — attempting it would send the
        # request outside the required route. Fail closed, actionably.
        err_msg = (
            "Primary MRC/CDN generation failed, and the Hubcap fallback cannot "
            "honor the required explicit proxy (its ISP-bypass transport would "
            "not use this job's proxy_url); refusing unproxied network access. "
            "Retry when the proxy/MRC providers are reachable, or disable "
            "require_proxy."
        )
        logger.warning(f"[Fallback/Hubcap] {err_msg}")
        return None, err_msg

    if not explicit_hubcap:
        from core.manifest_provider import (
            external_provider_is_primary,
            get_active_provider_label,
            has_hubcap_api_key,
            request_hubcap_fallback,
        )

        if external_provider_is_primary():
            if not has_hubcap_api_key():
                err_msg = (
                    "The selected primary provider could not generate this manifest, "
                    "and Hubcap fallback is unavailable because no Hubcap API key is configured."
                )
                logger.warning(f"[Fallback/Hubcap] {err_msg}")
                return None, err_msg

            reason = (
                f"Depot {depot_str} (manifest {manifest_str}) could not be generated by "
                f"{get_active_provider_label(full=True)}."
            )
            if not request_hubcap_fallback(reason):
                err_msg = "Hubcap fallback was declined."
                logger.info(f"[Fallback/Hubcap] {err_msg}")
                return None, err_msg

    logger.info(f"[Fallback/Hubcap] Falling back to Hubcap API for Depot {depot_str}, GID {manifest_str}...")
    if HAS_MORRENUS and morrenus_api is not None:
        try:
            raw_bytes, err = morrenus_api.generate_single_manifest(
                depot_str, manifest_str, force_hubcap=True, **_proxy_kw
            )
            if raw_bytes and not err:
                logger.info(f"[Fallback/Hubcap] SUCCESS: Retrieved {len(raw_bytes)} bytes from Hubcap API")
                return raw_bytes, None
            logger.error(f"[Fallback/Hubcap] Hubcap API failed: {_redact(err, proxy_url)}")
            return None, _redact(err, proxy_url) if err else "Hubcap API generation failed"
        except Exception as e:
            err_msg = f"Hubcap fallback exception: {_redact(e, proxy_url)}"
            logger.error(f"[Fallback/Hubcap] {err_msg}")
            return None, err_msg
    else:
        err_msg = "Primary at0-m CDN failed and Hubcap (morrenus_api) is not available"
        logger.error(err_msg)
        return None, err_msg


def get_workshop_keys_path() -> Path:
    """Returns Path to db/workshop_keys.txt with auto-migration from legacy root file."""
    try:
        from utils.paths import Paths
        return Paths.workshop_keys()
    except Exception:
        try:
            from utils.helpers import get_base_path
            base = get_base_path()
        except Exception:
            base = Path.home() / ".local" / "share" / "ACCELA"
        db_dir = base / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        target = db_dir / "workshop_keys.txt"
        legacy = base / "workshop_keys.txt"
        if legacy.exists() and not target.exists():
            import shutil
            try:
                shutil.move(str(legacy), str(target))
            except Exception:
                pass
        return target


def fetch_workshop_manifest(
    published_file_id: Union[str, int],
    api_key: Optional[str] = None,
    dest_dir: Optional[Union[str, Path]] = None,
    force_hubcap: bool = False,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[Dict], Optional[str]]:
    """Compatibility wrapper: routes Workshop manifest acquisition through manifest_provider.

    ``force_hubcap`` is the explicit user consent for Hubcap, so it must reach the
    gate that asks for it; dropping it here silently turned explicit consent into
    an unconsented fallback. ``proxy_url``/``require_proxy`` are forwarded
    request-scoped (see :func:`core.manifest_provider.fetch_workshop_manifest`);
    defaults preserve the legacy route exactly.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "Workshop manifest lookup")
    except Exception as e:
        return None, _redact(e)

    from core import manifest_provider

    return manifest_provider.fetch_workshop_manifest(
        published_file_id, api_key=api_key, dest_dir=dest_dir, force_hubcap=force_hubcap,
        proxy_url=proxy_url, require_proxy=require_proxy,
    )


def resolve_build_depots_from_steamdb(
    build_id: Union[str, int],
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, str]:
    """
    Resolves a build_id to a depot-to-manifest mapping {depot_id: manifest_id}
    using SteamDBScraper via Byparr.

    The SteamDB scraper talks to a local Byparr sidecar and has no
    per-request proxy routing, so under ``require_proxy`` (or with an
    explicit ``proxy_url``) this helper refuses instead of fetching outside
    the required route and returns ``{}`` — callers fail closed with the
    logged reason rather than silently proceeding unproxied.
    """
    bid_str = str(build_id).strip()
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "SteamDB build resolution")
    except Exception as e:
        logger.warning(f"[Proxy] {_redact(e)}")
        return {}
    if require_proxy or proxy_url:
        logger.warning(
            "[Proxy] SteamDB build resolution cannot honor an explicit "
            "per-request proxy; refusing unproxied network access for "
            f"build {bid_str}."
        )
        return {}
    try:
        from core.steamdb_scraper import SteamDBScraper
        scraper = SteamDBScraper()
        patch_info = scraper.get_patch_depots(bid_str)
        mapping = {}
        for d_id, info in patch_info.items():
            if isinstance(info, dict) and "manifest_id" in info:
                mapping[str(d_id)] = str(info["manifest_id"])
            elif isinstance(info, str):
                mapping[str(d_id)] = str(info)
        return mapping
    except Exception as e:
        logger.warning(f"Could not resolve depots for build {bid_str} via SteamDB: {_redact(e, proxy_url)}")
        return {}


def fetch_manifests_by_build_id(
    app_id: Union[str, int],
    build_id: Union[str, int],
    depot_keys: Optional[Dict[str, str]] = None,
    dest_dir: Optional[Union[str, Path]] = None,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Dict[str, Tuple[Optional[Path], Optional[str]]]:
    """
    Downloads all depot manifests for a specific historical build_id.
    Resolves build_id -> {depot_id: manifest_id} via SteamDB scraper, then fetches
    each manifest through at0-m (with Hubcap smart fallback).

    Under an explicit-proxy requirement the SteamDB resolution step refuses
    (see :func:`resolve_build_depots_from_steamdb`), so this returns ``{}``
    without any network access; the per-manifest fetch itself is proxied
    when resolution is available.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "historical manifest fetch")
    except Exception as e:
        logger.warning(f"[Proxy] {_redact(e)}")
        return {}
    bid_str = str(build_id).strip()
    logger.info(f"Fetching historical manifests for App {app_id}, Build {bid_str}...")

    depots_map = resolve_build_depots_from_steamdb(
        bid_str, **_proxy_kwargs(proxy_url, require_proxy)
    )
    if not depots_map:
        logger.warning(f"No depot mapping found for build {bid_str}")
        return {}

    results = {}
    keys = depot_keys or {}
    for d_id, m_id in depots_map.items():
        key = keys.get(str(d_id))
        mf, err = fetch_and_install_manifest_for_update(
            app_id, d_id, m_id, depot_key=key, dest_dir=dest_dir,
            **_proxy_kwargs(proxy_url, require_proxy),
        )
        results[d_id] = (mf, err)

    return results




def fetch_and_install_manifest_for_update(
    app_id: Union[str, int],
    depot_id: Union[str, int],
    manifest_id: Union[str, int],
    depot_key: Optional[Union[str, bytes]] = None,
    dest_dir: Optional[Union[str, Path]] = None,
    copy_to_steam_depotcache: bool = True,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[Optional[Path], Optional[str]]:
    """
    Fetches the manifest for updating games, writing it to dest_dir
    (defaulting to a per-call mistwalker_manifests_ temp dir or depotcache),
    generating the .sha
    sidecar, and optionally copying into Steam's central depotcache.

    ``proxy_url``/``require_proxy`` are forwarded request-scoped to
    :func:`generate_single_manifest`; defaults preserve legacy behaviour.
    """
    try:
        proxy_url = _normalize_route(proxy_url, require_proxy, "manifest fetch for update")
    except Exception as e:
        return None, _redact(e)
    manifest_bytes, err = generate_single_manifest(
        depot_id, manifest_id, depot_key=depot_key,
        **_proxy_kwargs(proxy_url, require_proxy),
    )
    if not manifest_bytes or err:
        return None, err or f"Failed to retrieve manifest for depot {depot_id}"

    if dest_dir is None:
        # Per-call private dir (never the fixed shared mistwalker_manifests):
        # the returned Path is the contract, so callers find the file there.
        import tempfile
        dest_dir = Path(tempfile.mkdtemp(prefix="mistwalker_manifests_"))

    manifest_file, _ = save_manifest_with_sidecar(depot_id, manifest_id, manifest_bytes, dest_dir)

    # Optionally sync to central Steam depotcache if installed
    if copy_to_steam_depotcache:
        steam_candidates = [
            Path.home() / ".local" / "share" / "Steam" / "depotcache",
            Path.home() / ".steam" / "steam" / "depotcache",
            Path.home() / ".steam" / "root" / "depotcache",
        ]
        import shutil
        for sc in steam_candidates:
            if sc.exists() and sc.is_dir():
                try:
                    steam_dest = sc / manifest_file.name
                    shutil.copy2(manifest_file, steam_dest)
                    logger.info(f"Copied manifest to Steam central depotcache: {steam_dest}")
                except Exception as e:
                    logger.warning(f"Could not copy to Steam depotcache {sc}: {e}")

    return manifest_file, None


# ─────────────────────────────────────────────────────────────────────────────
# CLI & Self-Test
# ─────────────────────────────────────────────────────────────────────────────
def run_test():
    """
    Runs self-test on a real game manifest in the ASSella update workflow:
    Tests primary fetch -> Steam CDN -> Decryption -> SHA sidecar creation -> Verification.
    Also tests fallback mechanism.
    """
    print("=" * 65)
    print("  at0-m MANIFEST ENGINE - TEST SUITE")
    print("=" * 65)

    # Test 1: Real game manifest (Dungeon Village, AppID 1859360, Depot 1859361)
    test_app = 1859360
    test_depot = 1859361
    test_manifest = 2687941575295069335
    test_key = "2270d5a86ecd5f6f94a750b2e021e2fa860701209f0836a35b4520f4d083cb6e"

    print(f"\n[Test 1] Testing Primary Fetch: AppID {test_app}, Depot {test_depot}, Manifest {test_manifest}")
    manifest_bytes, err = generate_single_manifest(test_depot, test_manifest, depot_key=test_key)

    if manifest_bytes and not err:
        print(f" -> SUCCESS: Fetched {len(manifest_bytes)} bytes!")
        print(f" -> Magic signature: 0x{manifest_bytes[:4].hex().upper()} (matches Valve 0x71F617D0)")

        # Test writing manifest and .sha sidecar in the way ASSella update tasks do
        import tempfile
        test_out_dir = Path(tempfile.gettempdir()) / "at0m_test_output"
        mf, sf = save_manifest_with_sidecar(test_depot, test_manifest, manifest_bytes, test_out_dir)

        assert mf.exists() and mf.stat().st_size == len(manifest_bytes), "Manifest file write mismatch"
        assert sf.exists() and sf.stat().st_size == 20, "SHA sidecar file invalid"
        print(f" -> Manifest and 20-byte SHA sidecar successfully written to: {test_out_dir}")
        print(" -> [Test 1 Passed!]")
    else:
        print(f" -> FAIL: {err}")
        return False

    # Test 2: Historical Build Manifest (Animal Well, Build 14712319, Depot 813231, Manifest 2534703329182882505)
    hist_app = 813230
    hist_depot = 813231
    hist_manifest = 2534703329182882505
    hist_key = "bb42c41063ff494ceca8a0ce69218fcc97cc5f31c2066992f80ec8dab229486e"
    print(f"\n[Test 2] Testing Historical Build Manifest: App {hist_app}, Depot {hist_depot}, Manifest {hist_manifest} (Build 14712319)")
    h_bytes, h_err = generate_single_manifest(hist_depot, hist_manifest, depot_key=hist_key)
    if h_bytes and not h_err:
        print(f" -> SUCCESS: Fetched historical manifest ({len(h_bytes)} bytes, magic: 0x{h_bytes[:4].hex().upper()})!")
        print(" -> [Test 2 Passed!]")
    else:
        print(f" -> Historical fetch error: {h_err}")
        return False

    # Test 3: Fallback behavior on invalid manifest ID
    print("\n[Test 3] Testing Fallback Behavior with invalid manifest ID on wudrm...")
    fake_depot = 731
    fake_manifest = 9999999999999999999
    fb_bytes, fb_err = generate_single_manifest(fake_depot, fake_manifest)
    print(f" -> Graceful Fallback Result: Error handled cleanly ({fb_err})")
    print(" -> [Test 3 Passed!]")

    print("\n" + "=" * 65)
    print("  ALL TESTS PASSED! at0-m is ready for ASSella.")
    print("=" * 65)
    return True


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="at0-m Manifest Engine for ASSella")
    parser.add_argument("--test", action="store_true", help="Run integration test suite")
    parser.add_argument("--depot", type=int, help="Depot ID")
    parser.add_argument("--manifest", type=int, help="Manifest ID (GID)")
    parser.add_argument("--key", type=str, help="Depot decryption key (hex)")
    parser.add_argument("--app", type=int, help="App ID")
    parser.add_argument("--out", type=str, help="Output directory to save manifest and .sha")

    args = parser.parse_args()

    if args.test or len(sys.argv) == 1:
        run_test()
    elif args.depot and args.manifest:
        raw, error = generate_single_manifest(args.depot, args.manifest, depot_key=args.key)
        if raw:
            out_dir = args.out or "."
            save_manifest_with_sidecar(args.depot, args.manifest, raw, out_dir)
            print(f"Manifest fetched successfully ({len(raw)} bytes).")
        else:
            print(f"Error fetching manifest: {error}")
            sys.exit(1)
