import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import logging
import requests
from typing import List, Dict, Any, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from utils.settings import get_settings
from utils.paths import Paths
from utils.helpers import get_base_path, get_dotnet_path
from core import steam_helpers
from core.download_engine import (
    format_eta,
    format_speed_label,
    format_wire_speed,
    proxy_provider_kwargs,
    redact_proxy_text,
    redact_proxy_url,
    shutdown_process,
)

logger = logging.getLogger(__name__)

try:
    import psutil
except ImportError:
    logger.debug(
        "Failed to import 'psutil'. Workshop cancels will only terminate the "
        "top-level downloader process."
    )
    psutil = None

class DownloadWorkshopTask(QObject):
    progress = pyqtSignal(str)
    progress_percentage = pyqtSignal(int)
    # Visible status label (cap + requested region), consumed by
    # TaskManager's speed label like the depot tasks' speed_update.
    speed_update = pyqtSignal(str)
    completed = pyqtSignal()
    error = pyqtSignal(tuple)

    def __init__(self):
        super().__init__()
        self._is_running = True
        self.process: Optional[subprocess.Popen] = None
        self._owned_pgid = None
        self._kuroko_manager = None
        # Effective (display) cap/region: seeded from the run-start
        # launch-policy snapshot, then worker telemetry wins when present
        # (requested_cell_id 0 clears a preset region token).
        self._effective_speed_limit_bps = 0
        self._effective_cell_id = 0
        self._ws_wire_prev = 0
        self._ws_wire_time = 0.0
        self._ws_wire_ema = 0.0
        self._ws_last_speed_emit = 0.0
        self.ddm_exe = str(Paths.depot_downloader_dll())
        self.manifests_dir = os.path.join(get_base_path(), "manifests")
        self.keys_file = str(Paths.workshop_keys())
        os.makedirs(self.manifests_dir, exist_ok=True)

    @property
    def is_running_flag(self) -> bool:
        return self._is_running

    def _note_worker_telemetry(self, ev):
        """Effective cap/region from worker fields (display only).

        ``speed_limit_bps`` on job_started/progress is authoritative
        (including explicit 0); ``requested_cell_id`` only on job_started,
        where a present 0 (explicit servers / LANcache route) clears any
        preset region instead of falsely naming the lost cellid.
        """
        if not isinstance(ev, dict):
            return
        if "speed_limit_bps" in ev:
            try:
                self._effective_speed_limit_bps = max(
                    0, int(ev.get("speed_limit_bps") or 0)
                )
            except (TypeError, ValueError) as field_err:
                logger.debug(f"[WorkshopDownload] Ignoring invalid speed_limit_bps telemetry: {field_err}")
        if ev.get("type") in ("job_started", "route_resolved") and "requested_cell_id" in ev:
            try:
                self._effective_cell_id = max(0, int(ev.get("requested_cell_id") or 0))
            except (TypeError, ValueError) as field_err:
                logger.debug(f"[WorkshopDownload] Ignoring invalid requested_cell_id telemetry: {field_err}")

    def _emit_status_label(self, phase_text=None, speed_text=None, eta_text=None):
        self.speed_update.emit(
            format_speed_label(
                speed_text,
                eta_text=eta_text,
                phase_text=phase_text,
                speed_limit_bps=getattr(self, "_effective_speed_limit_bps", 0),
                cell_id=getattr(self, "_effective_cell_id", 0),
            )
        )

    @property
    def _wireproxy_manager(self):
        """Backward-compatibility alias for _kuroko_manager."""
        return self._kuroko_manager

    @_wireproxy_manager.setter
    def _wireproxy_manager(self, value):
        self._kuroko_manager = value

    @staticmethod
    def _process_tree(proc: subprocess.Popen) -> list:
        """Return the downloader and every child it spawned (empty if psutil is absent)."""
        if not psutil:
            return []
        try:
            parent = psutil.Process(proc.pid)
            return parent.children(recursive=True) + [parent]
        except psutil.Error as ps_err:
            logger.debug(f"[WorkshopDownload] psutil could not read the process tree: {ps_err}")
            return []

    @classmethod
    def _kill_process_tree(cls, proc: subprocess.Popen) -> None:
        """SIGKILL the downloader and every child it spawned."""
        for p in cls._process_tree(proc):
            try:
                p.kill()
            except psutil.Error as ps_err:
                logger.debug(f"[WorkshopDownload] psutil kill skipped for {p.pid}: {ps_err}")
        try:
            proc.kill()  # no-op if the tree kill already reaped it
        except Exception as e:
            logger.error(f"Failed to kill Workshop DepotDownloader: {e}")

    @classmethod
    def _terminate_process_tree(cls, proc: subprocess.Popen) -> None:
        """SIGTERM the downloader and every child it spawned.

        DepotDownloader spawns children, so terminating the parent alone leaves them
        downloading. The tree is resumed first (a paused one never runs its SIGTERM
        handler), as DownloadDepotsTask.stop() does.
        """
        tree = cls._process_tree(proc)
        for p in tree:
            try:
                p.resume()
            except psutil.Error as ps_err:
                logger.debug(f"[WorkshopDownload] psutil resume skipped for {p.pid}: {ps_err}")
        import signal as _sig
        if hasattr(_sig, "SIGCONT"):
            try:
                os.kill(proc.pid, _sig.SIGCONT)
            except OSError as sig_err:
                logger.debug(f"[WorkshopDownload] SIGCONT skipped: {sig_err}")
        # Signal the children too: they must stop with their parent, not be orphaned
        # mid-download. A child that already exited is simply skipped by psutil.
        for p in tree:
            try:
                p.terminate()
            except psutil.Error as ps_err:
                logger.debug(f"[WorkshopDownload] psutil terminate skipped for {p.pid}: {ps_err}")
        try:
            proc.terminate()
        except OSError as e:
            logger.error(f"Failed to terminate Workshop DepotDownloader: {e}")

    def stop(self):
        logger.info("Stopping Workshop Download Task...")
        self._is_running = False
        proc = self.process
        _pgid = getattr(self, "_owned_pgid", None)
        try:
            _parent_running = bool(proc) and proc.poll() is None
        except Exception:
            _parent_running = bool(proc)
        # Owned-group validity for scheduling even when the leader is
        # already reaped: captured pgid must be this proc's own pid
        # (helper re-validates before signalling; stale/foreign pgids are
        # never signalled). Lifecycle owner state is this stop() call
        # itself (_is_running=False above) — no timer fires without it.
        _has_owned_group = bool(
            proc is not None
            and isinstance(_pgid, int)
            and not isinstance(_pgid, bool)
            and _pgid > 1
            and _pgid == getattr(proc, "pid", None)
        )
        if proc is not None and (_parent_running or _has_owned_group):

            def _escalate(p=proc, _pgid=_pgid):
                # Independent bounded escalation (Timer thread): a child
                # ignoring SIGTERM is SIGKILLed (whole owned group) so the
                # reader thread can never strand on silent stdout after
                # stop() — even if the parent already exited leaving a
                # group descendant holding the pipe. No-op if all dead.
                shutdown_process(
                    p,
                    grace_timeout=3,
                    kill_timeout=2,
                    terminate_tree=self._terminate_process_tree,
                    kill_tree=self._kill_process_tree,
                    owned_pgid=_pgid,
                )

            if not _parent_running:
                # Leader already reaped: schedule group cleanup anyway
                # (descendant may still hold inherited stdout).
                timer = threading.Timer(0.0, _escalate)
                timer.daemon = True
                timer.start()
            elif getattr(self, "_omega_machine", False) and proc.stdin is not None:
                # omega_factor honours a cooperative cancel on stdin and
                # flushes its journal/resume state; SIGTERM would race it.
                # Escalate only after a grace window.
                try:
                    proc.stdin.write('{"cmd": "cancel"}\n')
                    proc.stdin.flush()
                    proc.stdin.close()
                except (OSError, ValueError) as err:
                    logger.debug(f"[WorkshopDownload] Cooperative cancel failed: {err}")
                    self._terminate_process_tree(proc)
                else:
                    timer = threading.Timer(3.0, _escalate)
                    timer.daemon = True
                    timer.start()
            else:
                self._terminate_process_tree(proc)
                timer = threading.Timer(3.0, _escalate)
                timer.daemon = True
                timer.start()
        manager, self._kuroko_manager = self._kuroko_manager, None
        if manager is not None:
            try:
                manager.stop()
            except Exception as e:
                logger.debug(f"[WorkshopDownload] Error stopping stealth proxy manager on cancel: {e}")

    def log(self, msg: str):
        # Central guarantee: no workshop status/log line ever echoes a raw
        # proxy credential (URLs, command logs, provider errors).
        self.progress.emit(redact_proxy_text(msg))

    def fetch_manifest(self, wid: str, api_key: str, proxy_url=None, require_proxy: bool = False):
        try:
            from core import manifest_provider
            _prov_kw = proxy_provider_kwargs(
                manifest_provider.fetch_workshop_manifest, proxy_url, require_proxy
            )
            if _prov_kw is None:
                self.log(
                    "  [Error] Manifest request blocked: proxied fetch unavailable "
                    "(provider cannot route per-client); refusing direct fetch."
                )
                return None
            result, err = manifest_provider.fetch_workshop_manifest(
                wid, api_key=api_key, dest_dir=self.manifests_dir, **_prov_kw
            )
            if result and not err:
                return result
            if err:
                self.log(f"  [Error] Manifest request failed: {err}")
            return None
        except Exception as e:
            self.log(f"  [Error] Manifest request error: {e}")
            return None

    def key_exists(self, appid: str):
        if not os.path.exists(self.keys_file): return False
        with open(self.keys_file, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip().startswith(f"{appid};"): return True
        return False

    def save_key(self, appid: str, key: str):
        os.makedirs(os.path.dirname(self.keys_file), exist_ok=True)
        with open(self.keys_file, "a", encoding="utf-8") as f:
            f.write(f"{appid};{key}\n")

    def _get_dir_size(self, path: str) -> int:
        total = 0
        for dirpath, _, filenames in os.walk(path):
            for fn in filenames:
                try: total += os.path.getsize(os.path.join(dirpath, fn))
                except OSError: pass
        return total

    def _parse_acf_block(self, text: str) -> dict:
        result = {}
        stack = [result]
        current_key = None
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("//"): continue
            tokens = re.findall(r'"[^"]*"|\{|\}', s)
            for tok in tokens:
                if tok == "{":
                    new = {}
                    if current_key is not None:
                        stack[-1][current_key] = new
                        stack.append(new)
                        current_key = None
                elif tok == "}":
                    if len(stack) > 1: stack.pop()
                else:
                    val = tok.strip('"')
                    if current_key is None: current_key = val
                    else:
                        stack[-1][current_key] = val
                        current_key = None
        return result

    def _get_steam_account_id(self) -> str:
        loginusers_candidates = [
            os.path.expanduser("~/.local/share/Steam/config/loginusers.vdf"),
            os.path.expanduser("~/.steam/steam/config/loginusers.vdf"),
            os.path.expanduser("~/.steam/root/config/loginusers.vdf"),
        ]
        for p in loginusers_candidates:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                    match = re.search(r'"(7656119[0-9]+)"', content)
                    if match:
                        steamid64 = int(match.group(1))
                        return str(steamid64 - 76561197960265728)
                except Exception:
                    pass
        return "0"

    def _write_acf(self, path: str, appid: str, items: dict):
        existing = {}
        root_meta = {}
        now = str(int(time.time()))
        account_id = self._get_steam_account_id()

        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read()
            parsed = self._parse_acf_block(raw)
            aw = parsed.get("AppWorkshop", {})
            root_meta = {
                k: v for k, v in aw.items()
                if k not in ("WorkshopItemsInstalled", "WorkshopItemDetails", "NeedsUpdate", "NeedsDownload", "SizeOnDisk")
                and isinstance(v, str)
            }
            installed = aw.get("WorkshopItemsInstalled", {})
            details = aw.get("WorkshopItemDetails", {})

            for wid, d in details.items():
                existing[wid] = {
                    "size": str(installed.get(wid, {}).get("size", "0")),
                    "timeupdated": str(d.get("timeupdated", now)),
                    "manifest": str(d.get("manifest", installed.get(wid, {}).get("manifest", ""))),
                    "timetouched": str(d.get("timetouched", now)) if str(d.get("timetouched", "0")) != "0" else now,
                    "subscribedby": str(d.get("subscribedby") or account_id),
                }

            for wid, d in installed.items():
                if wid not in existing:
                    existing[wid] = {
                        "size": str(d.get("size", "0")),
                        "timeupdated": str(d.get("timeupdated", now)),
                        "manifest": str(d.get("manifest", "")),
                        "timetouched": now,
                        "subscribedby": account_id,
                    }
                else:
                    if d.get("size") and str(d.get("size")) != "0":
                        existing[wid]["size"] = str(d["size"])
                    if d.get("manifest"):
                        existing[wid]["manifest"] = str(d["manifest"])

        # Check existing content directories on disk if sizes are 0
        content_parent = os.path.join(os.path.dirname(path), "content", appid)
        if os.path.exists(content_parent):
            for wid in existing:
                if existing[wid]["size"] in ("0", ""):
                    wid_dir = os.path.join(content_parent, wid)
                    if os.path.exists(wid_dir):
                        existing[wid]["size"] = str(self._get_dir_size(wid_dir))

        for wid, info in items.items():
            prev = existing.get(wid, {})
            existing[wid] = {
                "size": str(info.get("size", prev.get("size", "0"))),
                "timeupdated": str(info.get("timeupdated", prev.get("timeupdated", now))),
                "manifest": str(info.get("manifest", prev.get("manifest", ""))),
                "timetouched": now,
                "subscribedby": str(prev.get("subscribedby") or account_id),
            }

        total_size = sum(int(d["size"]) for d in existing.values() if str(d.get("size", "")).isdigit())

        def q(v): return f'"{v}"'
        lines = ['"AppWorkshop"', '{', f'\t"appid"\t\t{q(appid)}']
        lines.append(f'\t"SizeOnDisk"\t\t{q(str(total_size))}')
        lines.append('\t"NeedsUpdate"\t\t"0"')
        lines.append('\t"NeedsDownload"\t\t"0"')
        lines.append(f'\t"TimeLastUpdated"\t\t{q(now)}')

        for k, v in root_meta.items():
            if k not in ("appid", "SizeOnDisk", "NeedsUpdate", "NeedsDownload", "TimeLastUpdated"):
                lines.append(f'\t{q(k)}\t\t{q(v)}')

        lines.extend(['\t"WorkshopItemsInstalled"', '\t{'])
        for wid, d in existing.items():
            lines.extend([
                f'\t\t{q(wid)}',
                '\t\t{',
                f'\t\t\t"size"\t\t{q(d["size"])}',
                f'\t\t\t"timeupdated"\t\t{q(d["timeupdated"])}',
                f'\t\t\t"manifest"\t\t{q(d["manifest"])}',
                '\t\t}'
            ])
        lines.extend(['\t}', '\t"WorkshopItemDetails"', '\t{'])
        for wid, d in existing.items():
            lines.extend([
                f'\t\t{q(wid)}',
                '\t\t{',
                f'\t\t\t"manifest"\t\t{q(d["manifest"])}',
                f'\t\t\t"timeupdated"\t\t{q(d["timeupdated"])}',
                f'\t\t\t"timetouched"\t\t{q(d["timetouched"])}',
                f'\t\t\t"subscribedby"\t\t{q(d["subscribedby"])}',
                f'\t\t\t"latest_timeupdated"\t\t{q(d["timeupdated"])}',
                f'\t\t\t"latest_manifest"\t\t{q(d["manifest"])}',
                '\t\t}'
            ])
        lines.extend(['\t}', '}'])
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def apply_steam_integration(self, appid: str, wid: str, manifest_id: str, mod_dir: str, dest_path: str):
        acf_path = os.path.join(dest_path, "steamapps", "workshop", f"appworkshop_{appid}.acf")
        size = self._get_dir_size(mod_dir)
        now = int(time.time())
        try:
            self._write_acf(acf_path, appid, {wid: {"size": size, "timeupdated": now, "manifest": manifest_id}})
            self.log(f"  [OK] ACF updated -> {acf_path}")
        except Exception as e:
            self.log(f"  [Error] Failed to update ACF: {e}")



    def run(self, workshop_data: Dict[str, Any]):
        wids = workshop_data["wids"]
        api_key = workshop_data["api_key"]
        max_downloads = workshop_data["max_downloads"]
        cellid = workshop_data.get("cellid")
        steam_integration = workshop_data["steam_integration"]
        dest_path = workshop_data["dest_path"]

        total_items = len(wids)
        percentage_regex = re.compile(r"(\d{1,3}(?:\.\d{1,2})?)%")

        # Launch policy (shared helper in core.download_engine), snapshot
        # at run start: DDM uses the queued workshop concurrency FIXED;
        # Omega ignores it entirely (internal worker AIMD defaults) and
        # instead receives the explicit speed-cap snapshot. The legacy
        # external autotuner is gone — nothing is read or learned here.
        from utils.settings import get_download_cell_id
        _settings = get_settings()
        if not cellid:
            _cid = get_download_cell_id(_settings)
            if _cid > 0:
                cellid = str(_cid)
        try:
            _fixed_n = max(1, min(30, int(max_downloads)))
        except (TypeError, ValueError):
            _fixed_n = 8

        from core.download_engine import (
            OmegaLaunchPolicy,
            capped_omega_fallback_error,
            omega_worker_capability_error,
            omega_worker_missing_capabilities,
            resolve_active_omega_binary,
        )

        try:
            _policy_cell = int(cellid) if cellid else 0
        except (TypeError, ValueError) as cell_err:
            logger.debug(f"[WorkshopDownload] Ignoring invalid queued cellid {cellid!r}: {cell_err}")
            _policy_cell = 0
        _policy = OmegaLaunchPolicy.snapshot(_settings, cell_id=_policy_cell)

        omega_bin = resolve_active_omega_binary(_settings)
        # Display seed: telemetry may refine these per item, the launch
        # snapshot itself stays in _policy for every spawned command.
        # DDM has no cap: its effective display cap stays 0 (region only).
        self._effective_speed_limit_bps = _policy.speed_limit_bps if omega_bin else 0
        self._effective_cell_id = _policy.cell_id
        if not omega_bin:
            # Capped Omega selection with no worker must never silently
            # fall back to unlimited DDM; cap 0 keeps the old fallback and
            # an explicit DDM selection is unaffected (see helper).
            _fallback_err = capped_omega_fallback_error(_settings, omega_available=False)
            if _fallback_err:
                self.log(f"  [Error] {_fallback_err}")
                self.error.emit((RuntimeError, _fallback_err, None))
                return
        if omega_bin:
            _missing = omega_worker_missing_capabilities(omega_bin, _policy.speed_limit_args())
            if _missing:
                _cap_err = omega_worker_capability_error(omega_bin, _missing)
                self.log(f"  [Error] {_cap_err}")
                self.error.emit((RuntimeError, _cap_err, None))
                return
        dotnet_exe = None if omega_bin else get_dotnet_path()
        if not omega_bin and not dotnet_exe:
            self.log("  [Error] dotnet runtime not found. Please install .NET 9 runtime.")
            self.error.emit((RuntimeError, ".NET 9 runtime not found", None))
            return

        proxy_url = None
        self._proxy_info_tag = None
        failover_from = None
        while self._is_running:
            try:
                from utils.kuroko import resolve_stealth_proxy_url
                proxy_url, self._kuroko_manager = resolve_stealth_proxy_url(_settings, failover_from=failover_from)
                if self._kuroko_manager:
                    endpoint_id = getattr(self._kuroko_manager, "endpoint_id", None)
                    if endpoint_id:
                        if endpoint_id == "warp":
                            mode_display = "WARP"
                        elif endpoint_id.startswith("wg:"):
                            prof_name = Path(endpoint_id[3:]).stem
                            mode_display = f"WireGuard ({prof_name})"
                        elif endpoint_id.startswith("custom"):
                            mode_display = "Custom"
                        else:
                            mode_display = endpoint_id.capitalize()
                    else:
                        mode = _settings.value("stealth_proxy_mode", "warp", type=str).strip().lower()
                        mode_display = "WARP" if mode == "warp" else ("WireGuard" if mode == "wireguard" else mode.capitalize())
                    endpoint = redact_proxy_url(self._kuroko_manager.proxy_url)
                    self._proxy_info_tag = f"[via Stealth: {mode_display} ({endpoint})]"
                    self.log(f"  Stealth proxy active: {mode_display} ({endpoint})")
                elif proxy_url:
                    endpoint = redact_proxy_url(proxy_url)
                    self._proxy_info_tag = f"[via Stealth: Proxy ({endpoint})]"
                    self.log(f"  Routing download through custom proxy: {endpoint}")
                break
            except Exception as e:
                self.log(f"  [Error] Stealth proxy setup failed: {e}")
                if not self._is_running:
                    self.completed.emit()
                    return
                from utils.kuroko import prompt_stealth_fallback
                # Omega fails closed on prompt timeout (silence is never
                # consent to drop the proxy); DDM keeps its legacy
                # timeout-proceeds-direct behavior unchanged.
                action = prompt_stealth_fallback(
                    redact_proxy_text(str(e)), on_timeout="cancel" if omega_bin else "direct"
                )
                if action == "retry":
                    self.log("  Retrying stealth connection (reconnecting/rotating)...")
                    failover_from = getattr(getattr(self, "_kuroko_manager", None), "endpoint_id", None) or "active"
                    if self._kuroko_manager:
                        self._kuroko_manager.stop()
                        self._kuroko_manager = None
                    continue
                elif action == "direct":
                    self.log("  [Warning] Stealth proxy failed. Proceeding with direct download per user request.")
                    proxy_url = None
                    self._kuroko_manager = None
                    break
                else:
                    self._is_running = False
                    self.log("  Download cancelled due to stealth connection failure.")
                    self.error.emit((type(e), f"Stealth proxy error: {redact_proxy_text(e)}", None))
                    return

        from utils.helpers import get_dotnet_env
        dotnet_env = get_dotnet_env()

        _succeeded = 0
        _failed = 0
        _failed_ids = []
        try:
            for idx, wid in enumerate(wids):
                if not self._is_running:
                    break

                self.log(f"\n{'─' * 52}\n  Workshop ID : {wid}\n  -> Fetching manifest...")
                if omega_bin:
                    # Request-scoped proxying for the manifest provider
                    # (required exactly when this run acquired a proxy;
                    # explicit-direct/disabled stays unrequired). DDM
                    # keeps provider defaults unchanged.
                    info = self.fetch_manifest(
                        wid, api_key,
                        proxy_url=proxy_url,
                        require_proxy=bool(proxy_url),
                    )
                else:
                    info = self.fetch_manifest(wid, api_key)
                if not info:
                    self.log("  [Error] Could not fetch manifest. Skipping.")
                    _failed += 1
                    _failed_ids.append(wid)
                    continue

                appid = info["appid"]
                manifest_id = info["manifest_id"]
                depot_key = info["depot_key"]
                manifest_path = info["manifest_path"]

                self.log(f"  [OK] App ID     : {appid}\n  [OK] Manifest ID: {manifest_id}\n  [OK] Manifest   : {manifest_path}")

                if not depot_key:
                    try:
                        from managers.depot_key_manager import DepotKeyManager
                        depot_key = DepotKeyManager.get_instance().get_depot_key(str(appid))
                    except Exception as key_err:
                        logger.debug(f"[DownloadWorkshopTask] DepotKeyManager lookup failed for {appid}: {key_err}")

                if not depot_key:
                    if self.key_exists(appid):
                        self.log(f"  [OK] Depot key for App ID {appid} already cached in keys file.")
                    else:
                        self.log("  [Error] No depot key found for App ID. Skipping.")
                        _failed += 1
                        _failed_ids.append(wid)
                        continue
                else:
                    if not self.key_exists(appid):
                        self.save_key(appid, depot_key)
                        self.log(f"  [OK] Key saved  : {appid};{depot_key[:10]}...")
                    else:
                        self.log(f"  [OK] Depot key for App ID {appid} already cached.")

                if steam_integration and dest_path:
                    out_dir = os.path.join(dest_path, "steamapps", "workshop", "content", appid, wid)
                else:
                    out_dir = os.path.join(dest_path, "mods", appid, wid)

                if omega_bin:
                    # Internal AIMD defaults (no -max-downloads from any
                    # settings/queue value) + explicit speed-cap snapshot.
                    cmd = [
                        omega_bin,
                        "--machine",
                        "--ignore-stdin-eof",
                        "-app", appid,
                        "-ugc", wid,
                        "-manifestfile", manifest_path,
                        "-depotkeys", self.keys_file,
                        "-dir", out_dir,
                    ] + _policy.auto_downloads_args() + _policy.speed_limit_args()
                else:
                    cmd = [
                        dotnet_exe, self.ddm_exe,
                        "-app", appid,
                        "-ugc", wid,
                        "-manifestfile", manifest_path,
                        "-depotkeys", self.keys_file,
                        "-dir", out_dir,
                        "-max-downloads", str(_fixed_n),
                    ]
                if proxy_url:
                    cmd.extend(["-proxy", str(proxy_url)])
                if cellid:
                    cmd += ["-cellid", str(cellid)]

                self.log(f"  → Running    : {' '.join(map(str, cmd))}")

                proc = None
                owned_pgid = None
                try:
                    self._omega_machine = bool(omega_bin)
                    _session_kw = (
                        {"start_new_session": True} if os.name == "posix" else {}
                    )
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE if omega_bin else None,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=dotnet_env,
                        **_session_kw,
                    )
                    self.process = proc
                    owned_pgid = proc.pid if os.name == "posix" else None
                    self._owned_pgid = owned_pgid
                    # Per-item display state: reseed from the launch
                    # snapshot, then this worker's telemetry refines it.
                    self._effective_speed_limit_bps = _policy.speed_limit_bps if omega_bin else 0
                    self._effective_cell_id = _policy.cell_id
                    self._ws_wire_prev = 0
                    self._ws_wire_time = 0.0
                    self._ws_wire_ema = 0.0
                    self._ws_last_speed_emit = 0.0
                    self._ws_flood = 0
                    self._ws_flood_last = 0.0
                    self._ws_flood_last_line = ""
                    omega_failed = False
                    ws_start_mono = time.monotonic()
                    ws_depots_req = None
                    ws_depots_done = set()
                    ws_files_comp = 0
                    ws_files_skip = 0
                    ws_wire_max = 0
                    ws_chunks_seen = 0
                    ws_job_fin = False
                    ws_job_wire = None
                    ws_job_chunks = None
                    ws_job_retries = None
                    ws_reused = None
                    ws_route = None
                    ws_region = None
                    ws_eff_route_known = False
                    ws_eff_route = None
                    ws_eff_region = None
                    ws_lan_detected = None
                    ws_fallback_occurred = None
                    ws_fallback_reason = None
                    ws_auth_needed = None
                    ws_auth_recoveries = None
                    for line in proc.stdout:
                        if not self._is_running:
                            if omega_bin and proc.stdin is not None and proc.poll() is None:
                                try:
                                    proc.stdin.write('{"cmd": "cancel"}\n')
                                    proc.stdin.flush()
                                    proc.stdin.close()
                                except (OSError, ValueError) as cancel_err:
                                    logger.debug(f"[WorkshopDownload] Cooperative cancel failed: {cancel_err}")
                                    proc.terminate()
                            else:
                                proc.terminate()
                            break
                        line_str = line.rstrip()
                        if omega_bin and line_str.startswith("{"):
                            try:
                                ev = json.loads(line_str)
                            except ValueError as jerr:
                                logger.debug(f"[WorkshopDownload] Non-JSON line ignored: {jerr}")
                            else:
                                self._note_worker_telemetry(ev)
                                etype = ev.get("type", "")
                                if etype == "job_started":
                                    if ev.get("depots") is not None:
                                        ws_depots_req = int(ev.get("depots") or 0)
                                    r_val = str(ev.get("server_source") or "").strip().lower()
                                    if r_val:
                                        ws_route = r_val
                                        if r_val in ("explicit", "lancache"):
                                            ws_region = "N/A"
                                        elif r_val == "directory":
                                            rc = int(ev.get("requested_cell_id", 0) or 0)
                                            ws_region = "auto" if rc <= 0 else f"cell_{rc}"
                                    self._emit_status_label(phase_text="Downloading...")
                                elif etype == "progress":
                                    comp = ev.get("completed_bytes", 0) or 0
                                    tot = ev.get("total_bytes", 0) or 0
                                    if ev.get("wire_bytes_total") is not None:
                                        ws_wire_max = max(ws_wire_max, int(ev.get("wire_bytes_total") or 0))
                                    if "reused_bytes" in ev:
                                        ws_reused = int(ev.get("reused_bytes") or 0)
                                    if tot > 0:
                                        item_percent = (comp / tot) * 100.0
                                        total_percent = int(((idx + (item_percent / 100.0)) / total_items) * 100)
                                        total_percent = max(0, min(100, total_percent))
                                        self.progress_percentage.emit(total_percent)
                                    _now_ws = time.time()
                                    _wire = ev.get("wire_bytes_total")
                                    if _wire is not None:
                                        _wire_val = float(_wire or 0)
                                        if (
                                            _wire_val > self._ws_wire_prev
                                            and self._ws_wire_time
                                            and _now_ws > self._ws_wire_time
                                        ):
                                            _inst = (_wire_val - self._ws_wire_prev) / max(
                                                _now_ws - self._ws_wire_time, 0.001
                                            )
                                            self._ws_wire_ema = (
                                                _inst
                                                if self._ws_wire_ema == 0
                                                else self._ws_wire_ema * 0.65 + _inst * 0.35
                                            )
                                        if _wire_val > self._ws_wire_prev:
                                            self._ws_wire_prev = _wire_val
                                        self._ws_wire_time = _now_ws
                                    if _now_ws - self._ws_last_speed_emit >= 0.5:
                                        self._ws_last_speed_emit = _now_ws
                                        if self._ws_wire_ema > 1024:
                                            _planned = float(ev.get("planned_wire_bytes") or 0)
                                            _eta = (
                                                format_eta(max(_planned - float(_wire or 0), 0) / self._ws_wire_ema)
                                                if _planned > float(_wire or 0)
                                                else "Calculating..."
                                            )
                                            self._emit_status_label(
                                                speed_text=format_wire_speed(self._ws_wire_ema),
                                                eta_text=_eta,
                                            )
                                        else:
                                            self._emit_status_label(phase_text="Downloading...")
                                elif etype == "phase":
                                    _phase_detail = f"{ev.get('phase', '')} {ev.get('filename', '')}".strip()
                                    if _phase_detail:
                                        _phase_detail = _phase_detail[0].upper() + _phase_detail[1:]
                                        self._emit_status_label(phase_text=f"{_phase_detail}...")
                                elif etype == "file_completed":
                                    ws_files_comp += 1
                                    self.log(f"    Completed: {ev.get('filename', '')}")
                                elif etype == "file_skipped":
                                    ws_files_skip += 1
                                elif etype == "chunk_completed":
                                    ws_chunks_seen += 1
                                    if ev.get("wire_bytes_total") is not None:
                                        ws_wire_max = max(ws_wire_max, int(ev.get("wire_bytes_total") or 0))
                                elif etype == "depot_finished":
                                    if ev.get("depot_id") is not None:
                                        ws_depots_done.add(ev.get("depot_id"))
                                    ws_files_comp = int(ev.get("files_completed", ws_files_comp) or ws_files_comp)
                                    ws_files_skip = int(ev.get("files_skipped", ws_files_skip) or ws_files_skip)
                                elif etype == "chunk_failed":
                                    from core.tasks.omega_download_task import redact_diagnostic_text

                                    self._ws_flood += 1
                                    self._ws_flood_last_line = redact_diagnostic_text(ev.get("message", ""))
                                    if self._ws_flood_last == 0.0:
                                        self._ws_flood_last = time.time()
                                elif etype == "depot_failed":
                                    from core.tasks.omega_download_task import redact_diagnostic_text

                                    omega_failed = True
                                    self.log(f"    [Error] {redact_diagnostic_text(ev.get('message', ''))}")
                                elif etype == "route_resolved":
                                    if ev.get("effective_route") is not None:
                                        ws_eff_route_known = True
                                        ws_eff_route = str(ev.get("effective_route")).strip().lower() or None
                                        if ws_eff_route == "directory":
                                            rc = int(ev.get("requested_cell_id", 0) or 0)
                                            ws_eff_region = "auto" if rc <= 0 else f"cell_{rc}"
                                        elif ws_eff_route:
                                            ws_eff_region = "N/A"
                                    if ev.get("lancache_detected") is not None:
                                        ws_lan_detected = bool(ev.get("lancache_detected"))
                                    if ev.get("fallback_occurred") is not None:
                                        ws_fallback_occurred = bool(ev.get("fallback_occurred"))
                                    if ev.get("fallback_reason"):
                                        ws_fallback_reason = str(ev.get("fallback_reason"))
                                    if ev.get("auth_needed") is not None:
                                        ws_auth_needed = bool(ev.get("auth_needed"))
                                    if ev.get("auth_recovery_count") is not None:
                                        ws_auth_recoveries = int(ev.get("auth_recovery_count") or 0)
                                elif etype == "job_finished":
                                    ws_job_fin = True
                                    ws_job_wire = int(ev.get("wire_bytes", 0) or 0)
                                    ws_job_chunks = int(ev.get("chunks_fetched", 0) or 0)
                                    ws_job_retries = int(ev.get("retries", 0) or 0)
                                    if ev.get("requested_route"):
                                        ws_route = str(ev["requested_route"]).strip().lower()
                                    if "effective_route" in ev:
                                        ws_eff_route_known = True
                                        raw_eff = ev.get("effective_route")
                                        if raw_eff is None:
                                            ws_eff_route = None
                                            ws_eff_region = None
                                        else:
                                            ws_eff_route = str(raw_eff).strip().lower() or None
                                            if ws_eff_route == "directory":
                                                rc = int(ev.get("requested_cell_id", 0) or 0)
                                                ws_eff_region = "auto" if rc <= 0 else f"cell_{rc}"
                                            elif ws_eff_route:
                                                ws_eff_region = "N/A"
                                    if "lancache_detected" in ev and ev.get("lancache_detected") is not None:
                                        ws_lan_detected = bool(ev.get("lancache_detected"))
                                    if "fallback_occurred" in ev and ev.get("fallback_occurred") is not None:
                                        ws_fallback_occurred = bool(ev.get("fallback_occurred"))
                                    if ev.get("fallback_reason"):
                                        ws_fallback_reason = str(ev.get("fallback_reason"))
                                    if "auth_needed" in ev and ev.get("auth_needed") is not None:
                                        ws_auth_needed = bool(ev.get("auth_needed"))
                                    if "auth_recovery_count" in ev and ev.get("auth_recovery_count") is not None:
                                        ws_auth_recoveries = int(ev.get("auth_recovery_count") or 0)
                                    if not ev.get("success"):
                                        omega_failed = True
                                continue
                        _ll = line_str.lower()
                        if "chunk" in _ll and ("error" in _ll or "timeout" in _ll or "failed" in _ll):
                            from core.tasks.omega_download_task import redact_diagnostic_text

                            _now = time.time()
                            self._ws_flood += 1
                            self._ws_flood_last_line = redact_diagnostic_text(line_str)
                            if self._ws_flood_last == 0.0:
                                self._ws_flood_last = _now
                            if _now - self._ws_flood_last >= 5.0:
                                if self._ws_flood > 1:
                                    self.log(
                                        f"    [chunk retry] {self._ws_flood} chunk errors. Last: {self._ws_flood_last_line}"
                                    )
                                else:
                                    self.log(f"    {self._ws_flood_last_line}")
                                self._ws_flood = 0
                                self._ws_flood_last = _now
                                self._ws_flood_last_line = ""
                            continue
                        if line_str.strip().startswith("Downloading depot ") and getattr(self, "_proxy_info_tag", None):
                            line_str = f"{line_str.strip()} {self._proxy_info_tag}"
                        if line_str.strip().startswith("Downloading depot "):
                            # DDM (and non-machine) status: region only, no cap.
                            self._emit_status_label(phase_text="Downloading...")
                        from core.tasks.omega_download_task import redact_diagnostic_text

                        self.log(f"    {redact_diagnostic_text(line_str)}")

                        # Calculate dynamic multi-item progress
                        match = percentage_regex.search(line_str)
                        if match:
                            try:
                                item_percent = float(match.group(1))
                                total_percent = int(((idx + (item_percent / 100.0)) / total_items) * 100)
                                total_percent = max(0, min(100, total_percent))
                                self.progress_percentage.emit(total_percent)
                            except ValueError:
                                pass

                    if self._ws_flood > 0 and self._ws_flood_last_line:
                        if self._ws_flood > 1:
                            self.log(f"    [chunk retry] {self._ws_flood} chunk errors. Last: {self._ws_flood_last_line}")
                        else:
                            self.log(f"    {self._ws_flood_last_line}")
                        self._ws_flood = 0
                    # Shared bounded reaping (stdin close -> tree terminate
                    # -> wait -> tree kill -> wait -> stream closes). A
                    # wedged DepotDownloader can never block run() forever.
                    shutdown_process(
                        proc,
                        grace_timeout=3,
                        kill_timeout=5,
                        terminate_tree=self._terminate_process_tree,
                        kill_tree=self._kill_process_tree,
                        wait_first_timeout=10,
                        owned_pgid=owned_pgid,
                    )
                    self.process = None
                    self._owned_pgid = None

                    if omega_bin:
                        from core.tasks.omega_download_task import format_omega_summary
                        ws_outcome = (
                            "cancelled"
                            if not self._is_running
                            else ("success" if (proc.returncode == 0 and not omega_failed) else "failed")
                        )
                        logger.info(
                            format_omega_summary(
                                {
                                    "engine": "omega_factor",
                                    "appid": str(appid),
                                    "attempt": 1,
                                    "outcome": ws_outcome,
                                    "depots_requested": ws_depots_req,
                                    "depots_completed": len(ws_depots_done),
                                    "files_completed": ws_files_comp,
                                    "files_skipped": ws_files_skip,
                                    "wire_bytes": ws_job_wire if ws_job_fin else ws_wire_max,
                                    "stats_complete": ws_job_fin,
                                    "chunks_fetched": (
                                        ws_job_chunks
                                        if ws_job_fin
                                        else (ws_chunks_seen if ws_chunks_seen > 0 else None)
                                    ),
                                    "retries": ws_job_retries if ws_job_fin else None,
                                    "elapsed_s": max(0.0, time.monotonic() - ws_start_mono),
                                    "speed_limit_bps": getattr(self, "_effective_speed_limit_bps", 0),
                                    "requested_route": ws_route,
                                    "requested_region": ws_region,
                                    "effective_route_known": ws_eff_route_known,
                                    "effective_route": ws_eff_route,
                                    "effective_region": ws_eff_region,
                                    "lancache_detected": ws_lan_detected,
                                    "fallback_occurred": ws_fallback_occurred,
                                    "fallback_reason": ws_fallback_reason,
                                    "auth_needed": ws_auth_needed,
                                    "auth_recovery_count": ws_auth_recoveries,
                                    "reused_bytes": ws_reused,
                                }
                            )
                        )

                    if proc.returncode == 0 and not omega_failed:
                        self.log(f"  [OK] Download complete -> {out_dir}")
                        _succeeded += 1
                    else:
                        self.log(f"  [Error] DepotDownloader exited with code {proc.returncode}.")
                        _failed += 1
                        _failed_ids.append(wid)
                        continue
                except Exception as e:
                    # A reader/launch exception must never orphan the child:
                    # bounded-reap whatever was spawned before moving on.
                    if proc is not None:
                        shutdown_process(
                            proc,
                            grace_timeout=3,
                            kill_timeout=2,
                            terminate_tree=self._terminate_process_tree,
                            kill_tree=self._kill_process_tree,
                            owned_pgid=owned_pgid,
                        )
                        if self.process is proc:
                            self.process = None
                            self._owned_pgid = None
                    self.log(f"  [Error] Failed to launch DepotDownloader: {e}")
                    _failed += 1
                    _failed_ids.append(wid)
                    continue

            if steam_integration and dest_path:
                self.log("  → Applying Steam integration...")
                self.apply_steam_integration(appid, wid, manifest_id, out_dir, dest_path)
        finally:
            manager, self._kuroko_manager = self._kuroko_manager, None
            if manager is not None:
                try:
                    manager.stop()
                except Exception as e:
                    logger.debug(f"[WorkshopDownload] Error stopping stealth proxy manager: {e}")

        if not self._is_running:
            self.log("\n  Download task cancelled by user.")
            self.completed.emit()
            return

        if _failed:
            # Never claim batch success over failed/skipped items: all-
            # failed and partial batches are explicit job failures (no
            # 100%, no completed/history success). Steam integration was
            # only ever applied to individually successful items.
            if _succeeded == 0:
                _fail_msg = (
                    f"All {len(wids)} workshop item(s) failed "
                    f"({', '.join(str(_w) for _w in _failed_ids)}); nothing was downloaded."
                )
            else:
                _fail_msg = (
                    f"Workshop download incomplete: {_failed} of {len(wids)} item(s) failed "
                    f"({', '.join(str(_w) for _w in _failed_ids)}); {_succeeded} succeeded."
                )
            self.log(f"  [Error] {_fail_msg}")
            self.error.emit((RuntimeError, _fail_msg, None))
            return

        self.log(f"\n{'─' * 52}\n  All tasks finished.")
        self.progress_percentage.emit(100)
        self.completed.emit()
