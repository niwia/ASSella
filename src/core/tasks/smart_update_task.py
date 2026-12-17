"""
SmartUpdateTask — Assembles game_data for a manifest update using:
  1. Cached depot AES keys + AppToken from DepotKeyManager (SQLite)
  2. Live Steam PICS data (game name, installdir, build ID, depot list)
  3. The configured manifest generator (Wudrm/ManifestDeX/Hubcap) for live GIDs

It never downloads a bundle just because a manifest is missing: a bundle is
only fetched when a depot key is absent (``needs_keys``). Provider failures
are reported as typed signals so the caller can explain what actually failed
instead of silently falling back to a stale full zip.
"""

import importlib.util
import io
import logging
import time
import zipfile
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, pyqtSignal

from managers.depot_key_manager import DepotKeyManager
from core.steam_api import get_depot_info_from_api
from core import morrenus_api
from utils.branch_helpers import resolve_branch_manifest_gid
from utils.helpers import get_base_path
from utils.settings import get_settings

try:
    from utils.isp_bypass import execute_hubcap_request
except ImportError:
    execute_hubcap_request = None

logger = logging.getLogger(__name__)


def acquire_preparation_proxy(required: Optional[bool] = None):
    """Acquire the request-scoped stealth route for one preparation run.

    ``required`` is the logical job's immutable policy snapshot, taken once
    at dispatch (see ``SmartUpdateTask``/``_handle_smart_update``):

    * ``None`` (legacy callers) -> snapshot current settings here, once;
    * ``True`` -> a route is mandatory: fails closed if Stealth is now
      disabled or no endpoint is available, never silently direct;
    * ``False`` (explicitly unrequired job) -> ``(None, None, False)``
      without reading settings at all.

    Returns ``(proxy_url, manager, require_proxy)``. Enabled-but-unrouted —
    including a resolver returning an empty URL — raises RuntimeError
    (credential-redacted message) *before* any network access. The caller
    owns ``manager`` (when not None) and must pass it to
    :func:`release_preparation_proxy` exactly once. Must be called from a
    worker thread: resolving a tunnel can take seconds.
    """
    from utils.kuroko.redact import redact_proxy_text

    if required is False:
        return None, None, False
    if required is None:
        from utils.kuroko.categories import cdn_requires_route

        if not cdn_requires_route(settings=get_settings()):
            return None, None, False

    # Join an in-flight warm-up with a bounded wait instead of racing it
    # (same first step as DownloadDepotsTask._setup_stealth_proxy).
    try:
        from utils.kuroko import ensure_stealth_started

        ensure_stealth_started(timeout=10.0)
    except Exception as e:
        logger.debug(f"[SmartUpdate] Stealth warm-up join skipped: {redact_proxy_text(e)}")

    from utils.kuroko import resolve_stealth_proxy_url

    try:
        proxy_url, manager = resolve_stealth_proxy_url()
    except Exception as e:
        raise RuntimeError(
            "Stealth proxy is enabled but no endpoint could be started "
            f"({redact_proxy_text(e)}); refusing direct network access for "
            "this preparation. Retry, or disable Stealth proxy in Settings."
        ) from None
    if not proxy_url or not str(proxy_url).strip():
        release_preparation_proxy(manager)
        raise RuntimeError(
            "Stealth proxy is enabled but no proxy endpoint is available; "
            "refusing direct network access for this preparation. Retry, "
            "or disable Stealth proxy in Settings."
        )
    return str(proxy_url).strip(), manager, True


def release_preparation_proxy(manager) -> None:
    """Release a manager from :func:`acquire_preparation_proxy` exactly once.

    A shared-tunnel handle's ``stop()`` is a no-op by design (the warm
    tunnel stays up for other jobs); a rotation manager's ``stop()`` tears
    down only its own wireproxy. ``None`` (disabled/custom) is a no-op.
    """
    if manager is None:
        return
    try:
        manager.stop()
    except Exception as e:
        from utils.kuroko.redact import redact_proxy_text

        logger.debug(
            f"[SmartUpdate] Error stopping preparation proxy manager: {redact_proxy_text(e)}"
        )


class SmartUpdateTask(QObject):
    """Assemble a complete game_data dict from live PICS + cached keys.

    Signals:
        progress(str)          — Human-readable step log
        finished(dict)         — Final game_data dict, ready for TaskManager
        needs_keys(list)       — Depot IDs whose keys are missing; empty means
                                 no cached keys at all
        provider_error(str)    — Manifest generation failed through every
                                 configured provider
        pics_error(str)        — Live Steam PICS lookup failed
        error(str)             — Unexpected failure / no stealth route; the
                                 run ended without any other terminal signal
    """

    progress = pyqtSignal(str)
    finished = pyqtSignal(dict)
    needs_keys = pyqtSignal(list)
    provider_error = pyqtSignal(str)
    pics_error = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, appid: str, game_name: str = "", branch: str = "public",
                 *, require_proxy: Optional[bool] = None, install_path: Optional[str] = None):
        super().__init__()
        self.appid = str(appid)
        self.game_name = game_name or f"App {appid}"
        self.branch = branch or "public"
        # Immutable job policy snapshot (bool only, never a URL): `None`
        # snapshots current settings at acquire time (legacy callers);
        # True/False pin the dispatch-time decision for every leg of this
        # logical job, including needs_keys/key-repair/retry continuations.
        self._job_require_proxy = require_proxy
        self.install_path = install_path

    @staticmethod
    def _extract_manifest_gid(manifests_dict: Optional[dict], branch: str = "public") -> Optional[str]:
        """Extracts the manifest GID for a given branch from PICS manifests dict.

        No public fallback for beta branches: a depot without an entry for the
        branch is not part of that branch's build, and substituting the public
        GID would assemble a "branch" bundle that actually installs public files.
        """
        return resolve_branch_manifest_gid({"manifests": manifests_dict}, branch)

    @staticmethod
    def _extract_manifest_mapping_from_zip(zip_bytes: io.BytesIO) -> dict:
        """Parses a zip and returns {depot_id: manifest_gid} mapping."""
        mapping = {}
        try:
            zip_bytes.seek(0)
            with zipfile.ZipFile(zip_bytes, "r") as zf:
                for filename in zf.namelist():
                    if not filename.endswith(".manifest"):
                        continue
                    stem = filename.replace(".manifest", "")
                    parts = stem.split("_")
                    if len(parts) == 2:
                        depot_id, manifest_gid = parts[0], parts[1]
                        mapping[depot_id] = manifest_gid
        except Exception as e:
            logger.error(f"Error parsing manifest zip: {e}")
        return mapping

    def run(self) -> None:
        logger.info(f"[SmartUpdate] Starting smart update for AppID {self.appid} ({self.game_name})")
        self.progress.emit(f"[Smart Update] Starting for {self.game_name} ({self.appid})...")


        try:
            self._execute()
        except Exception as e:
            # Redact before logging/emitting: transport exceptions can embed
            # a credentialed proxy URL, and exc_info would print it raw.
            from utils.kuroko.redact import redact_proxy_text

            msg = redact_proxy_text(e)
            logger.error(f"[SmartUpdate] Unexpected error for AppID {self.appid}: {msg}")
            self.error.emit(f"Smart update failed: {msg}")

    def _execute(self) -> None:
        dkm = DepotKeyManager()

        # ── STEP 1: Check cached depot keys ────────────────────────────────────
        self.progress.emit(f"[Smart Update] Step 1/4: Checking depot key cache for AppID {self.appid}...")
        from core.verify_flow import _has_usable_key

        keys = dkm.get_depot_keys(self.appid) or {}
        cached_keys = {str(k): v for k, v in keys.items() if _has_usable_key(keys, k)}

        if not cached_keys:
            reason = f"AppID {self.appid} has no cached depot keys."
            logger.warning(f"[SmartUpdate] {reason}")
            self.progress.emit(f"[Smart Update] {reason} Asking for the key bundle.")
            self.needs_keys.emit([])
            return

        logger.info(f"[SmartUpdate] Found {len(cached_keys)} cached depot key(s) for AppID {self.appid}")
        self.progress.emit(
            f"[Smart Update] Step 1 OK: {len(cached_keys)} depot key(s) cached "
            "(" + ", ".join(cached_keys.keys()) + ")"
        )

        cached_token = dkm.get_app_token(self.appid)
        if cached_token:
            logger.info(f"[SmartUpdate] AppToken loaded from depot_keys.db for AppID {self.appid}")
            self.progress.emit("[Smart Update] AppToken present in cache.")
        else:
            logger.debug(f"[SmartUpdate] No AppToken cached for AppID {self.appid} (may not be required)")
            self.progress.emit("[Smart Update] No AppToken cached (may be OK for public games).")

        # ── Preparation proxy lease (STEP 2 onwards touches the network) ─────
        # Acquired here, on the worker thread running this task, only once a
        # network leg is actually needed: the key-cache checks above are
        # local and may end in needs_keys without ever building a tunnel.
        # The (proxy_url, require_proxy) snapshot governs every remote call
        # below; the manager is released exactly once in the finally, on
        # every terminal path (finished / pics_error / provider_error /
        # needs_keys / unexpected exception).
        try:
            proxy_url, proxy_mgr, require_proxy = acquire_preparation_proxy(
                self._job_require_proxy
            )
        except Exception as e:
            # Fail closed: acquire errors are already credential-redacted by
            # the helper; redact again so no raw URL can reach the signal.
            from utils.kuroko.redact import redact_proxy_text

            msg = redact_proxy_text(e)
            logger.error(
                f"[SmartUpdate] Preparation proxy unavailable for AppID {self.appid}: {msg}"
            )
            self.error.emit(f"Smart Update preparation failed: {msg}")
            return
        if proxy_url:
            from utils.kuroko.redact import redact_proxy_url

            self.progress.emit(
                "[Smart Update] Routing preparation through stealth proxy "
                f"({redact_proxy_url(proxy_url)})..."
            )
        try:
            self._execute_online(proxy_url, require_proxy, cached_keys, cached_token)
        finally:
            release_preparation_proxy(proxy_mgr)

    def _execute_online(self, proxy_url, require_proxy, cached_keys, cached_token) -> None:
        from utils.kuroko.redact import redact_proxy_text

        # ── STEP 2: Fetch live Steam PICS data ─────────────────────────────────
        self.progress.emit("[Smart Update] Step 2/4: Fetching live PICS data from Steam...")
        t0 = time.time()
        try:
            pics_data = get_depot_info_from_api(
                int(self.appid), force_refresh=True,
                proxy_url=proxy_url, require_proxy=require_proxy,
            )
        except Exception as e:
            msg = redact_proxy_text(e, proxy_url=proxy_url)
            logger.error(f"[SmartUpdate] PICS fetch failed for AppID {self.appid}: {msg}")
            self.pics_error.emit(f"Steam PICS lookup failed: {msg}")
            return

        if not pics_data:
            # A SOCKS route can silently yield no PICS data when PySocks is
            # absent (e.g. ASSella launched with a system Python); name the
            # fix instead of the generic diagnostic. No proxy URL/credential.
            if str(proxy_url or "").strip().lower().startswith("socks") and (
                importlib.util.find_spec("socks") is None
            ):
                reason = (
                    f"Steam PICS lookup failed for AppID {self.appid} because PySocks "
                    "is missing: the SOCKS proxy route requires the 'socks' module, "
                    "which is not installed in ASSella's Python environment. "
                    "Install PySocks in ASSella's Python environment and restart "
                    "ASSella, then try again."
                )
            else:
                reason = f"Steam PICS returned no data for AppID {self.appid}"
            logger.warning(f"[SmartUpdate] {reason}")
            self.pics_error.emit(reason)
            return

        pics_elapsed = time.time() - t0
        game_name = pics_data.get("name") or self.game_name
        installdir = pics_data.get("installdir") or f"App_{self.appid}"

        # Use branch-specific build ID from PICS branches dict when available.
        # pics_data["buildid"] is always the *public* branch build ID.
        branch_bid = ""
        branches_map = pics_data.get("branches", {})
        if isinstance(branches_map, dict) and self.branch in branches_map:
            binfo = branches_map[self.branch]
            if isinstance(binfo, dict):
                branch_bid = str(binfo.get("buildid", ""))
        buildid = branch_bid or pics_data.get("buildid") or ""
        pics_depots = pics_data.get("depots", {})
        pics_depot_ids = {str(k) for k in pics_depots.keys()}

        logger.info(
            f"[SmartUpdate] PICS OK in {pics_elapsed:.2f}s — "
            f"Game: '{game_name}', Build: {buildid}, Depots: {pics_depot_ids}"
        )
        self.progress.emit(
            f"[Smart Update] Step 2 OK ({pics_elapsed:.2f}s): "
            f"'{game_name}' | Build ID: {buildid} | Depots: {sorted(pics_depot_ids)}"
        )

        # ── STEP 3: Build the target set from PICS + saved selection ──────────
        self.progress.emit("[Smart Update] Step 3/4: Building the live depot target set...")
        saved_depot_ids = self._read_saved_depot_ids()
        target_depots, missing_keys = self._build_target_depots(
            pics_depots, pics_data, saved_depot_ids, cached_keys
        )

        if missing_keys:
            self.progress.emit("[Smart Update] Selected depots need keys before they can be generated.")
            self.needs_keys.emit(sorted(missing_keys))
            return
        unresolved = saved_depot_ids.difference(target_depots)
        if unresolved:
            self.provider_error.emit(
                f"No live manifest for selected depots {sorted(unresolved)} on branch '{self.branch}'. "
                "Review your depot selection before updating."
            )
            return

        if not target_depots:
            reason = (
                f"No live manifest GIDs for AppID {self.appid} on branch '{self.branch}'. "
                f"Cached depots: {sorted(cached_keys)}; saved depots: {sorted(saved_depot_ids)}"
            )
            logger.warning(f"[SmartUpdate] {reason}")
            self.provider_error.emit(reason)
            return

        logger.info(
            f"[SmartUpdate] Identified {len(target_depots)} target depot(s) with live PICS GIDs "
            f"for branch '{self.branch}': {target_depots}"
        )

        # ── STEP 4: Tiered Manifest Generation Strategy ────────────────────────
        t0 = time.time()
        manifest_mapping = {}
        zip_bytes = None
        needed_count = len(target_depots)

        # ── TIER 0: Local GID Cache Check (0 API calls) ────────────────────────
        potential_zip = morrenus_api.get_manifest_zip_path(self.appid, self.branch)
        if potential_zip.exists():
            try:
                with open(potential_zip, "rb") as pzf:
                    local_zip_bytes = io.BytesIO(pzf.read())
                local_mapping = self._extract_manifest_mapping_from_zip(local_zip_bytes)
                if all(local_mapping.get(d_id) == str(d_gid) for d_id, d_gid in target_depots.items()):
                    logger.info(
                        f"[SmartUpdate] Tier 0 SUCCESS: exact manifest GID matches in "
                        f"{potential_zip.name}; skipping network generation."
                    )
                    self.progress.emit("[Smart Update] Local cached manifests are current. Skipping network fetch.")
                    zip_bytes = local_zip_bytes
                    manifest_mapping = {
                        did: gid for did, gid in local_mapping.items() if did in target_depots
                    }
            except Exception as e:
                logger.debug(f"[SmartUpdate] Tier 0 cache check error: {e}")

        # If Tier 0 did not satisfy all target depots, generate them remotely.
        if not manifest_mapping or not zip_bytes:
            if needed_count == 1:
                depot_id, gid = next(iter(target_depots.items()))
                self.progress.emit(
                    f"[Smart Update] Step 4/4: Single-depot target ({depot_id}) — generating manifest..."
                )
                logger.info(
                    f"[SmartUpdate] Generating single manifest for AppID {self.appid}, "
                    f"Depot {depot_id}, GID {gid}..."
                )
            else:
                self.progress.emit(
                    f"[Smart Update] Step 4/4: Generating {needed_count} depot manifests..."
                )
                logger.info(
                    f"[SmartUpdate] Generating {needed_count} depot manifests for AppID {self.appid}..."
                )

            gen_zip_buffer = io.BytesIO()
            gen_mapping = {}
            all_singles_ok = True
            fail_reason = ""

            with zipfile.ZipFile(gen_zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                for d_id, d_gid in target_depots.items():
                    logger.info(f"[SmartUpdate] Generating Depot {d_id} (GID {d_gid})...")
                    d_key = cached_keys.get(d_id)
                    from utils.manifest_resolver import cached_target_manifest

                    raw_bytes, s_err = cached_target_manifest(d_id, d_gid), None
                    if not raw_bytes:
                        raw_bytes, s_err = morrenus_api.generate_single_manifest(
                            d_id, d_gid, depot_key=d_key,
                            proxy_url=proxy_url, require_proxy=require_proxy,
                        )
                    if raw_bytes and not s_err:
                        from utils.manifest_resolver import sanitize_manifest_bytes, validate_manifest_identity
                        clean_bytes = sanitize_manifest_bytes(raw_bytes)
                        id_res = validate_manifest_identity(
                            clean_bytes,
                            expected_depot_id=d_id,
                            expected_manifest_id=d_gid,
                            allow_zip=True,
                        )
                        if id_res.valid:
                            zf.writestr(f"{d_id}_{d_gid}.manifest", clean_bytes)
                            gen_mapping[d_id] = d_gid
                        else:
                            fail_reason = f"Generated manifest rejected for depot {d_id} ({d_gid}): {id_res.reason}"
                            logger.warning(f"[SmartUpdate] {fail_reason}")
                            all_singles_ok = False
                            break
                    else:
                        fail_reason = s_err or f"Failed to generate manifest for depot {d_id}"
                        logger.warning(
                            f"[SmartUpdate] Manifest generation failed for Depot {d_id}: "
                            f"{redact_proxy_text(fail_reason, proxy_url=proxy_url)}"
                        )
                        all_singles_ok = False
                        break

            if all_singles_ok and len(gen_mapping) == needed_count:
                logger.info(f"[SmartUpdate] Manifest generation SUCCESS: {needed_count} depot(s).")
                zip_bytes = gen_zip_buffer
                manifest_mapping = gen_mapping
            else:
                reason = (
                    f"Could not generate manifests for AppID {self.appid} through the "
                    f"configured provider: "
                    f"{redact_proxy_text(fail_reason, proxy_url=proxy_url) or 'unknown error'}"
                )
                logger.error(f"[SmartUpdate] {reason}")
                self.progress.emit(f"[Smart Update] ERROR: {reason}")
                self.provider_error.emit(reason)
                return

        if not manifest_mapping or not zip_bytes:
            reason = f"Manifest generation returned no files for AppID {self.appid}"
            logger.error(f"[SmartUpdate] {reason}")
            self.provider_error.emit(reason)
            return

        # Save bundle zip to local cache
        self._save_generate_zip(zip_bytes, buildid)
        gen_elapsed = time.time() - t0

        logger.info(
            f"[SmartUpdate] Manifest fetch OK in {gen_elapsed:.2f}s — "
            f"{len(manifest_mapping)} manifest(s): {manifest_mapping}"
        )
        self.progress.emit(
            f"[Smart Update] Step 4 OK ({gen_elapsed:.2f}s): "
            f"{len(manifest_mapping)} manifest(s) fetched."
        )

        enriched_depots = {}
        for depot_id, gid in target_depots.items():
            key = cached_keys.get(depot_id)
            if not key:
                logger.warning(f"[SmartUpdate] Skipping depot {depot_id} without a key")
                continue
            depot_info = {"key": key, "desc": f"Depot {depot_id}"}
            pics_depot = self._pics_entry(pics_depots, depot_id) or {}
            if isinstance(pics_depot, dict):
                manifests_dict = pics_depot.get("manifests", {})
                branch_entry = manifests_dict.get(self.branch) if isinstance(manifests_dict, dict) else None
                if branch_entry is None and self.branch != "public" and isinstance(manifests_dict, dict):
                    branch_entry = manifests_dict.get("public")

                size_val = None
                if isinstance(branch_entry, dict):
                    size_val = branch_entry.get("size") or branch_entry.get("download")
                if not size_val:
                    size_val = pics_depot.get("maxsize") or pics_depot.get("size")
                if size_val:
                    depot_info["size"] = str(size_val)
                if pics_depot.get("oslist"):
                    depot_info["oslist"] = pics_depot["oslist"]
            enriched_depots[str(depot_id)] = depot_info

        # Discovery is not consent. Only the selector can add these to the job.
        unavailable = {}
        for did, info in self._discovered.items():
            if did in cached_keys:
                enriched_depots[did] = dict(info, key=cached_keys[did])
            else:
                unavailable[did] = dict(info, hubcap_status="missing_key")

        save_path = morrenus_api.get_manifest_zip_path(self.appid, self.branch)

        game_data = {
            "appid": self.appid,
            "game_name": game_name,
            "installdir": installdir,
            "buildid": buildid,
            "app_token": cached_token,
            "manifests": manifest_mapping,
            "depots": enriched_depots,
            "branch": self.branch,
            "zip_path": str(save_path),
            "_smart_update": True,
            "_smart_saved_depots": sorted(saved_depot_ids),
            "_smart_discovered": list(self._discovered),
            "missing_depots_from_hubcap": list(unavailable),
            "missing_depots_info": unavailable,
            "_live_gids": dict(manifest_mapping),
            # Job-snapshot policy flag ONLY (never the credentialed URL):
            # the queued zip parse reacquires its own lease under this
            # snapshot on its worker thread (see ProcessZipTask.run).
            "_require_proxy": bool(require_proxy),
        }

        if buildid:
            get_settings().setValue(f"fetched_buildid/{self.appid}", buildid)

        logger.info(
            f"[SmartUpdate] SUCCESS for AppID {self.appid} — "
            f"game_data assembled with {len(enriched_depots)} depot(s), buildid={buildid}"
        )
        self.progress.emit(
            f"[Smart Update] COMPLETE for '{game_name}' — "
            f"Build {buildid} | {len(enriched_depots)} depot(s) ready."
        )
        self.finished.emit(game_data)

    def _read_saved_depot_ids(self) -> set:
        """Prefer the selected installation over the global AppID fallback."""
        if self.install_path:
            from core.tasks.depot_reconcile import read_install_metadata

            meta = read_install_metadata(self.install_path)
            if meta.get("appid") and str(meta["appid"]) != self.appid:
                raise ValueError("Installed metadata belongs to a different app. Rescan the library.")
            if meta.get("selected_depots_list"):
                return {str(d) for d in meta["selected_depots_list"]}
        saved: set = set()
        depot_file = get_base_path() / "depots" / f"{self.appid}.depot"
        if not depot_file.exists():
            return saved
        try:
            for line in depot_file.read_text(encoding="utf-8", errors="replace").strip().splitlines():
                parts = line.split(":", 1)
                if parts and parts[0].strip():
                    saved.add(parts[0].strip())
        except Exception as e:
            logger.debug(f"[SmartUpdate] Could not read {depot_file}: {e}")
        return saved

    @staticmethod
    def _pics_entry(pics_depots: dict, depot_id: object) -> object:
        did = str(depot_id)
        entry = pics_depots.get(did)
        if entry is None and did.isdigit():
            entry = pics_depots.get(int(did))
        return entry

    def _gid_for_depot(self, dinfo: object) -> Optional[str]:
        if not isinstance(dinfo, dict):
            return None
        manifests_dict = dinfo.get("manifests", {})
        gid = self._extract_manifest_gid(manifests_dict, self.branch)
        if gid:
            return str(gid)
        if self.branch != "public" and isinstance(manifests_dict, dict) and "public" in manifests_dict:
            logger.info(
                f"[SmartUpdate] Depot has no manifest on branch '{self.branch}' "
                f"(only {sorted(manifests_dict.keys())}); it is not part of this branch's build."
            )
        return None

    def _build_target_depots(
        self,
        pics_depots: dict,
        pics_data: dict,
        saved_depot_ids: set,
        cached_keys: dict,
    ):
        """Return selected targets and missing selected keys; offer discoveries separately."""
        target: dict = {}
        self._discovered = {}

        for depot_id in cached_keys:
            did = str(depot_id)
            if saved_depot_ids and did not in saved_depot_ids:
                continue
            gid = self._gid_for_depot(self._pics_entry(pics_depots, did))
            if gid:
                target[did] = gid

        missing_keys = saved_depot_ids.difference(cached_keys)
        if not saved_depot_ids:
            return target, missing_keys

        try:
            from utils.depot_utils import check_hubcap_vs_steam_depots

            check = check_hubcap_vs_steam_depots(
                {did: None for did in saved_depot_ids},
                pics_depots,
                app_id=self.appid,
                branch=self.branch,
                base_languages=pics_data.get("baselanguages") or {},
                include_single_depot=True,
            )
        except Exception as e:
            logger.warning(f"[SmartUpdate] New-depot detection failed for AppID {self.appid}: {e}")
            return target, missing_keys

        for entry in check.get("missing_for_fetch", []) or []:
            try:
                did, gid, _name = entry
            except (TypeError, ValueError):
                continue
            did = str(did)
            if did == self.appid or did in saved_depot_ids:
                continue
            info = self._pics_entry(pics_depots, did)
            live_gid = self._gid_for_depot(info)
            if live_gid and live_gid == str(gid) and live_gid != "0":
                self._discovered[did] = dict(info, manifest_id=live_gid, name=_name)

        return target, missing_keys
    def _save_generate_zip(self, zip_bytes: io.BytesIO, buildid: str) -> None:
        """
        Saves the generate endpoint bundle as accela_fetch_{appid}.zip.
        Old manifest backup is currently disabled — only the latest is kept.
        """
        try:
            save_path = morrenus_api.get_manifest_zip_path(self.appid, self.branch)

            # Old manifest backup disabled — just overwrite
            if save_path.exists():
                save_path.unlink()

            # Write new zip
            zip_bytes.seek(0)
            with open(save_path, "wb") as f:
                f.write(zip_bytes.read())
            logger.info(f"[SmartUpdate] Saved generate bundle to {save_path}")

        except Exception as e:
            logger.warning(f"[SmartUpdate] Failed to save generate zip: {e}")
