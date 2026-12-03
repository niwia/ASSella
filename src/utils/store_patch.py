"""Steam Store button: shared switch, .cef-enable-remote-debugging, and CEF detection.

The button itself is a DOM patch injected into Steam's store webview over the
CEF debugging protocol. Either Uran (inside Steam, via Decky) or ASSella's
built-in CEF injector can draw it. When Uran is actively running under Decky
and managing the Store button, ASSella steps back and greys out its own CEF
controls so both never fight over the same webview.

The switch lives in the shared companion settings file, which is the same JSON
Uran's Decky toggle writes.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

SETTING_KEY = "steam_store_enabled"
CEF_PORTS = (8080, 8081, 8082)
STORE_HOST = "store.steampowered.com"
CEF_SENTINEL_FILENAME = ".cef-enable-remote-debugging"

_DECKY_RUNNING_TTL = 5.0
_decky_running_cache: Tuple[float, bool] = (0.0, False)
_PIPE_MODE_TTL = 5.0
_pipe_mode_cache: Tuple[float, bool] = (0.0, False)


def shared_settings_path() -> Path:
    from utils.companions import companion_settings_path

    return companion_settings_path()


def _read() -> Dict[str, Any]:
    from utils.companions import read_companion_settings

    return read_companion_settings()


def is_enabled() -> bool:
    """The switch as Uran/ASSella wrote it. Defaults to off for explicit opt-in."""
    return bool(_read().get(SETTING_KEY, False))


def set_enabled(value: bool) -> bool:
    from utils.companions import update_companion_settings

    return bool(update_companion_settings({SETTING_KEY: bool(value)}))


# ------------------------------------------------------- .cef-enable-remote-debugging

def _sentinel_root_candidates() -> List[Path]:
    """Return deduplicated existing Steam root directories."""
    raw: List[Path] = []
    try:
        from core.steam_helpers import get_steam_env

        steam_path = get_steam_env().steam_path
        if steam_path:
            raw.append(Path(steam_path))
    except Exception as e:
        logger.debug("[store_patch] get_steam_env failed: %s", e)

    home = Path.home()
    raw.extend([
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / ".steam" / "debian-installation",
        home / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
    ])

    seen = set()
    roots: List[Path] = []
    for candidate in raw:
        if not candidate.is_dir():
            continue
        try:
            resolved = candidate.resolve()
        except OSError as e:
            logger.debug("[store_patch] resolve failed for %s: %s", candidate, e)
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append(candidate)
    return roots


def get_cef_sentinel_path() -> Optional[Path]:
    """Return canonical Steam .cef-enable-remote-debugging sentinel path, or None if not found."""
    roots = _sentinel_root_candidates()
    return (roots[0] / CEF_SENTINEL_FILENAME) if roots else None


def get_all_cef_sentinel_paths() -> List[Path]:
    """Return .cef-enable-remote-debugging paths for all existing deduplicated Steam roots."""
    return [root / CEF_SENTINEL_FILENAME for root in _sentinel_root_candidates()]


def is_cef_sentinel_present() -> bool:
    """Return True if .cef-enable-remote-debugging exists in any Steam root folder."""
    return any(path.exists() for path in get_all_cef_sentinel_paths())


def set_cef_sentinel_enabled(enabled: bool) -> Tuple[bool, str]:
    """Create or remove .cef-enable-remote-debugging across all existing Steam root folders.

    Returns ``(ok, message)``. Steam reads this sentinel at startup, so a
    restart is needed if Steam is already running.
    """
    paths = get_all_cef_sentinel_paths()
    if not paths:
        return False, "Steam installation directory could not be located."

    if enabled:
        succeeded: List[Path] = []
        failed: List[Tuple[Path, str]] = []
        for path in paths:
            try:
                path.touch(exist_ok=True)
                succeeded.append(path)
            except OSError as e:
                logger.warning("[store_patch] Failed to create %s: %s", path, e)
                failed.append((path, str(e)))
        if not succeeded:
            return False, f"Failed to create {failed[0][0]}: {failed[0][1]}"
        if failed:
            failed_list = ", ".join(str(p) for p, _ in failed)
            return True, (
                f"Created {succeeded[0]} (failed on {failed_list}). "
                "Restart Steam if it is already running."
            )
        return True, f"Created {succeeded[0]}. Restart Steam if it is already running."

    removed: List[Path] = []
    failed_rm: List[Tuple[Path, str]] = []
    for path in paths:
        try:
            if path.exists():
                path.unlink()
                removed.append(path)
        except OSError as e:
            logger.warning("[store_patch] Failed to remove %s: %s", path, e)
            failed_rm.append((path, str(e)))
    if failed_rm:
        return False, f"Failed to remove {failed_rm[0][0]}: {failed_rm[0][1]}"
    if removed:
        return True, f"Removed {removed[0]}. Restart Steam to close the CEF port."
    return True, "CEF debugging sentinel was already removed."


# --------------------------------------------------------------- Uran gate

def is_decky_running() -> bool:
    """Fast /proc check to see if Decky Loader (PluginLoader) is currently running.

    Cached briefly: callers such as is_uran_managing_store() run from the
    settings UI, and a full /proc walk on every call freezes the GUI thread.
    """
    global _decky_running_cache
    if sys.platform != "linux":
        return False
    now = time.monotonic()
    cached_at, cached_val = _decky_running_cache
    if now - cached_at < _DECKY_RUNNING_TTL:
        return cached_val

    result = False
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                comm = (Path("/proc") / pid / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                if comm == "PluginLoader":
                    result = True
                    break
            except OSError as e:
                logger.debug("[store_patch] /proc/%s/comm read skipped: %s", pid, e)
                continue
    except OSError as e:
        logger.debug("[store_patch] /proc scan failed: %s", e)

    _decky_running_cache = (now, result)
    return result


def resolve_store_button_state() -> Dict[str, Any]:
    """Resolve the effective Store-button setting and who may draw the button.

    Uran's settings are authoritative when it is installed, because both
    projects share the same toggle. ``owner`` is ``"uran"`` only while Decky
    is actively running, so ASSella can take over when Uran is installed but
    inactive instead of leaving the Store page with no button.
    """
    installed = False
    decky_running = False
    enabled = False
    source = "default"
    try:
        from utils import companions

        info = companions.uran_info()
        installed = bool(info.get("installed"))
        if installed:
            enabled = bool((info.get("settings") or {}).get(SETTING_KEY, True))
            source = "uran"
            decky_running = bool(is_decky_running())
        else:
            raw = _read()
            if SETTING_KEY in raw:
                enabled = bool(raw.get(SETTING_KEY))
                source = "shared"
    except Exception as e:
        logger.debug("[store_patch] resolve_store_button_state failed: %s", e)
        raw = _read()
        if SETTING_KEY in raw:
            enabled = bool(raw.get(SETTING_KEY))
            source = "shared"

    if not enabled:
        owner = "none"
    elif installed and decky_running:
        owner = "uran"
    else:
        owner = "assella"

    return {
        "enabled": enabled,
        "owner": owner,
        "source": source,
        "uran_installed": installed,
        "decky_running": decky_running,
    }


def is_uran_managing_store() -> bool:
    """True when Uran is installed, Decky is actively running, and Uran's store toggle is on."""
    try:
        return resolve_store_button_state()["owner"] == "uran"
    except Exception as e:
        logger.debug("[store_patch] is_uran_managing_store check failed: %s", e)
        return False


def is_cef_pipe_mode_active() -> bool:
    """Fast cached /proc check for steamwebhelper running with --remote-debugging-pipe.

    Diagnostic only (for example when Millennium forces pipe mode and keeps TCP
    port 8080 closed).
    """
    global _pipe_mode_cache
    if sys.platform != "linux":
        return False
    now = time.monotonic()
    cached_at, cached_val = _pipe_mode_cache
    if now - cached_at < _PIPE_MODE_TTL:
        return cached_val

    result = False
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                proc_dir = Path("/proc") / pid
                comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                if comm != "steamwebhelper":
                    continue
                raw_cmd = (proc_dir / "cmdline").read_bytes()
                args = raw_cmd.split(b"\x00")
                if b"--remote-debugging-pipe" in args:
                    result = True
                    break
            except OSError as e:
                logger.debug("[store_patch] /proc/%s cmdline read skipped: %s", pid, e)
                continue
    except OSError as e:
        logger.debug("[store_patch] /proc scan for pipe mode failed: %s", e)

    _pipe_mode_cache = (now, result)
    return result


# --------------------------------------------------------------- detection

def is_store_url(url: str) -> bool:
    """Return True if *url* is an eligible store.steampowered.com page (excluding marketing popups)."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if (parsed.hostname or "").lower() != STORE_HOST:
        return False
    path = parsed.path or "/"
    if path == "/marketingmessages/list" or path.startswith("/marketingmessages/list/"):
        return False
    return True


def _probe_cef_port(timeout: float = 0.45) -> Tuple[Optional[int], List[Dict[str, Any]]]:
    """Probe CEF_PORTS and return ``(port, tabs)`` for the first responding port."""
    import requests

    for port in CEF_PORTS:
        try:
            resp = requests.get(f"http://localhost:{port}/json", timeout=timeout)
            if resp.status_code != 200:
                continue
            tabs = resp.json()
        except Exception as e:
            logger.debug("[store_patch] CEF probe on port %s failed: %s", port, e)
            continue
        if isinstance(tabs, list):
            return port, [t for t in tabs if isinstance(t, dict)]
    return None, []


def cef_targets(timeout: float = 0.45) -> List[Dict[str, Any]]:
    """Return all Steam Store CEF debugging targets from the active CEF port.

    Network I/O: call from a background thread, never on the GUI thread.
    """
    _, tabs = _probe_cef_port(timeout=timeout)
    return [
        tab
        for tab in tabs
        if tab.get("webSocketDebuggerUrl") and is_store_url(str(tab.get("url", "")))
    ]


def cef_status(timeout: float = 0.45) -> Dict[str, Any]:
    """Look for Steam's CEF debugging port and a Store tab on it.

    Network I/O: call from a background thread, never on the GUI thread.
    """
    port, tabs = _probe_cef_port(timeout=timeout)
    if port is not None:
        store_tab = next(
            (
                tab
                for tab in tabs
                if tab.get("webSocketDebuggerUrl") and is_store_url(str(tab.get("url", "")))
            ),
            None,
        )
        return {
            "available": True,
            "port": port,
            "store_tab": bool(store_tab),
            "url": str((store_tab or {}).get("url", "")),
            "websocket_url": str((store_tab or {}).get("webSocketDebuggerUrl", "")),
            "targets": len(tabs),
        }

    return {
        "available": False,
        "port": None,
        "store_tab": False,
        "url": "",
        "websocket_url": "",
        "targets": 0,
    }


# ------------------------------------------------------------ prerequisites

def blockers(at0m_enabled: bool, config_path: Optional[Path] = None) -> List[str]:
    """Reasons the switch must not be turned on. Empty means it is allowed."""
    reasons: List[str] = []
    if not at0m_enabled:
        reasons.append("Enable the at0-m engine on this tab first — the button feeds it.")
    if config_path is not None and not Path(config_path).exists():
        reasons.append("SLSsteam's config.yaml was not found, so there is nothing to write to.")
    return reasons


def host_status(uran_active: Optional[bool] = None) -> Dict[str, Any]:
    """Which component can draw the button on this machine."""
    if uran_active is None:
        uran_active = is_uran_managing_store()
    return {
        "uran": bool(uran_active),
        "assella": True,
    }


def describe(
    at0m_enabled: bool,
    cef: Optional[Dict[str, Any]] = None,
    uran_active: Optional[bool] = None,
    sentinel_present: Optional[bool] = None,
    pipe_mode: Optional[bool] = None,
    enabled: Optional[bool] = None,
) -> Tuple[str, str]:
    """(state text, severity) for the settings card.

    Pure formatting using pre-fetched ``cef`` status; never performs network I/O.
    """
    if not at0m_enabled:
        return ("Off — the at0-m engine is disabled", "warn")
    if uran_active is None:
        uran_active = is_uran_managing_store()
    if uran_active:
        if cef and cef.get("available"):
            if cef.get("store_tab"):
                return (f"Managed by Uran (Decky) — CEF {cef['port']} with Store page open", "ok")
            return (f"Managed by Uran (Decky) — CEF {cef['port']} found", "muted")
        return ("Managed by Uran (Decky is running)", "muted")
    if enabled is None:
        enabled = bool(resolve_store_button_state()["enabled"])
    if not enabled:
        return ("Off — no button is drawn inside Steam", "muted")
    if cef is None:
        return ("Checking Steam CEF port…", "muted")
    if not cef.get("available"):
        if pipe_mode:
            return (
                "On — Steam CEF is in pipe mode (--remote-debugging-pipe); "
                "remove Millennium or pipe flags to open port 8080",
                "warn",
            )
        if sentinel_present is None:
            sentinel_present = is_cef_sentinel_present()
        if sentinel_present:
            return ("On — .cef-enable-remote-debugging is set; restart Steam to open port", "warn")
        return ("On — CEF debugging is disabled; enable .cef-enable-remote-debugging below", "warn")
    if not cef.get("store_tab"):
        return (f"On — CEF {cef['port']} found; open a Store page to see it", "muted")
    return (f"On — CEF {cef['port']} with a Store page open (ASSella active)", "ok")
