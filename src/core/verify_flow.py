"""Authoritative manifest resolution for the Verify flow.

Verify must answer one question against *live* Steam data, never against the
24h update cache: do the local manifests match the current Steam PICS depot
GIDs? Tiers (cheapest first):

* ``LOCAL_CURRENT``  – 100% GID match, verify with the local bundle, 0 fetch.
* ``PROVIDER_REFRESH`` – stale GIDs but keys known: regenerate each manifest
  via ``generate_single_manifest`` (honours the user's manifest_provider
  setting, MRC + Steam CDN first, Hubcap fallback), rewrite the bundle.
* ``HUBCAP_FULL`` – brand-new depots (or stale depots) with no cached depot
  key: only a Hubcap full-zip fetch can supply the missing encryption key.
  This burns daily Hubcap quota, so the caller must ask the user first.
* ``OFFLINE`` – live PICS *and* the steamcmd fallback both failed: caller
  offers Retry / verify-with-local / Cancel. Never a hard error.

Pinned builds never reach this module: they verify strictly against the
pinned build zip with no network manifest resolution at all.

``VerifySession`` at the bottom owns the user-facing continuation (offline
retry, refresh-failure acceptance, the Hubcap quota choice) so callers only
render its prompts and submit the resulting bundle.
"""

import logging
import os
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

logger = logging.getLogger(__name__)

LOCAL_CURRENT = "local_current"
PROVIDER_REFRESH = "provider_refresh"
HUBCAP_FULL = "hubcap_full"
OFFLINE = "offline"

# Outcomes of the background resolution; the session turns them into the next
# user-visible step. Kept separate from the policy constants above because one
# policy can produce more than one continuation (refresh success/failure).
DOWNLOAD_FULL = "download_full"
LOCAL = "local"
REFRESHED = "refreshed"
HUBCAP = "hubcap"
ERROR = "error"


def read_bundle_gids(zip_path: Any) -> Dict[str, str]:
    """Read {depot_id: manifest_gid} from a cached Hubcap bundle zip.

    Also merges standalone ``{depot}_{gid}.manifest`` files for already-known
    depots (mirrors manifest_fetcher), so Tier-0 compares the full local set.
    """
    local: Dict[str, str] = {}
    try:
        zp = Path(zip_path)
    except Exception:
        return local
    if not zp.exists():
        return local
    try:
        with zipfile.ZipFile(zp, "r") as zr:
            for name in zr.namelist():
                if not name.endswith(".manifest"):
                    continue
                parts = os.path.basename(name).replace(".manifest", "").split("_")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    local[parts[0]] = parts[1]
    except Exception as e:
        logger.warning(f"[VerifyFlow] Failed to parse cached bundle {zp}: {e}")
        return {}

    try:
        from managers.depot_key_manager import DepotKeyManager
        known: set = set(local.keys())
        try:
            known.update(DepotKeyManager().get_depot_keys(_app_of_zip(zp)).keys())
        except Exception:
            pass
        try:
            from utils.helpers import get_base_path
            base = Path(get_base_path())
        except Exception:
            base = None
        standalone_dirs = [Path(tempfile.gettempdir()) / "mistwalker_manifests"]
        if base is not None:
            standalone_dirs.append(base / "manifests")
        for s_dir in standalone_dirs:
            if not s_dir.exists():
                continue
            for mf in s_dir.glob("*.manifest"):
                parts = mf.stem.split("_")
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    if parts[0] in known:
                        local[parts[0]] = parts[1]
    except Exception as e:
        logger.debug(f"[VerifyFlow] Standalone manifest scan failed: {e}")
    return local


def _app_of_zip(zip_path: Path) -> str:
    # accela_fetch_{appid}.zip / accela_fetch_{appid}_branch_{b}.zip /
    # accela_fetch_{appid}_build_{bid}.zip
    try:
        stem = zip_path.stem
        if stem.startswith("accela_fetch_"):
            rest = stem[len("accela_fetch_"):]
            return rest.split("_")[0]
    except Exception:
        pass
    return ""


def extract_bundle_token(zip_path: Any) -> Optional[str]:
    """Best-effort AppToken read from the bundle lua (for authenticated PICS)."""
    try:
        from utils.lua_parsing import extract_token
        with zipfile.ZipFile(zip_path, "r") as zr:
            luas = [n for n in zr.namelist() if n.endswith(".lua")]
            if luas:
                content = zr.read(luas[0]).decode("utf-8", errors="ignore")
                return extract_token(content)
    except Exception as e:
        logger.debug(f"[VerifyFlow] Token extract failed: {e}")
    return None


def get_live_depots(app_id: str, app_token: Optional[str] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Live depot map via PICS with steamcmd fallback (force_refresh=True).

    Returns (depots, full_data). Both empty on total failure (OFFLINE).
    """
    try:
        from core.steam_api import get_depot_info_from_api
        data = get_depot_info_from_api(str(app_id), app_token, force_refresh=True)
        if isinstance(data, dict) and isinstance(data.get("depots"), dict) and data["depots"]:
            return data["depots"], data
        logger.warning(f"[VerifyFlow] Live PICS+steamcmd returned no depots for AppID {app_id}")
    except Exception as e:
        logger.warning(f"[VerifyFlow] Live depot lookup failed for AppID {app_id}: {e}")
    return {}, {}


def decide_verify_source(
    app_id: str,
    branch: str,
    local_gids: Dict[str, str],
    live_depots: Dict[str, Any],
    live_data: Optional[Dict[str, Any]],
    cached_keys: Dict[str, str],
) -> Tuple[str, List[Dict[str, Any]], List[Tuple[str, str, str]]]:
    """Pick the verify tier. Returns (decision, refreshable_stale, hubcap_needed).

    * refreshable_stale: [{'depot_id','cached_manifest_id','current_manifest_id','name'}]
      with a known depot key — fetchable via provider/CDN for free.
    * hubcap_needed: [(depot_id, manifest_id, name)] with NO known key —
      only a Hubcap full zip can supply the key (quota cost: ask the user).
    """
    from utils.depot_utils import check_hubcap_vs_steam_depots

    live_data = live_data if isinstance(live_data, dict) else {}
    try:
        check = check_hubcap_vs_steam_depots(
            local_gids,
            live_depots,
            app_id=app_id,
            branch=branch or "public",
            base_languages=live_data.get("baselanguages"),
        )
    except Exception as e:
        logger.error(f"[VerifyFlow] Depot comparison failed for AppID {app_id}: {e}")
        return OFFLINE, [], []

    keys = {str(k): v for k, v in (cached_keys or {}).items()}
    refreshable: List[Dict[str, Any]] = []
    hubcap_needed: List[Tuple[str, str, str]] = []

    for stale in check.get("stale_depots", []):
        did = str(stale["depot_id"])
        if keys.get(did):
            refreshable.append(stale)
        else:
            hubcap_needed.append((did, str(stale["current_manifest_id"]), stale.get("name") or f"Depot {did}"))

    for missing_did, missing_mid, depot_name in check.get("missing_for_fetch", []):
        did = str(missing_did)
        if keys.get(did):
            refreshable.append({
                "depot_id": did,
                "cached_manifest_id": "",
                "current_manifest_id": str(missing_mid),
                "name": depot_name or f"Depot {did}",
            })
        else:
            hubcap_needed.append((did, str(missing_mid), depot_name or f"Depot {did}"))

    if hubcap_needed:
        return HUBCAP_FULL, refreshable, hubcap_needed
    if refreshable:
        return PROVIDER_REFRESH, refreshable, []
    return LOCAL_CURRENT, [], []


def refresh_via_provider(
    app_id: str,
    branch: str,
    cached_zip_path: Any,
    refresh_list: List[Dict[str, Any]],
    key_lookup: Optional[Callable[[str], Optional[str]]] = None,
    generate_fn: Optional[Callable[..., Tuple[Optional[bytes], Optional[str]]]] = None,
    manifest_dirs: Optional[List[Any]] = None,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Regenerate stale manifests via the user's provider and rewrite the bundle.

    Returns (updated_depot_ids, failed[(depot_id, error)]). Successful
    manifests are written to the standalone dirs AND spliced into the cached
    zip (old GID files replaced), mirroring manifest_fetcher.
    """
    from core import morrenus_api

    if generate_fn is None:
        generate_fn = morrenus_api.generate_single_manifest
    if key_lookup is None:
        def key_lookup(did: str) -> Optional[str]:
            try:
                from managers.depot_key_manager import DepotKeyManager
                return DepotKeyManager().get_depot_keys(str(app_id)).get(str(did))
            except Exception:
                return None
    if manifest_dirs is None:
        try:
            from utils.helpers import get_base_path
            base = Path(get_base_path())
        except Exception:
            base = None
        manifest_dirs = [Path(tempfile.gettempdir()) / "mistwalker_manifests"]
        if base is not None:
            manifest_dirs.append(base / "manifests")

    updated: List[str] = []
    failed: List[Tuple[str, str]] = []
    new_files: Dict[str, Tuple[str, str, bytes]] = {}

    for entry in refresh_list:
        did = str(entry["depot_id"])
        mid = str(entry["current_manifest_id"])
        old_mid = str(entry.get("cached_manifest_id") or "")
        key = key_lookup(did)
        try:
            raw_bytes, gen_err = generate_fn(did, mid, depot_key=key)
        except TypeError:
            # Test doubles / older signatures without depot_key
            try:
                raw_bytes, gen_err = generate_fn(did, mid)
            except Exception as e:
                raw_bytes, gen_err = None, str(e)
        except Exception as e:
            raw_bytes, gen_err = None, str(e)
        if raw_bytes:
            new_files[did] = (mid, old_mid, raw_bytes)
            updated.append(did)
            logger.info(f"[VerifyFlow] Refreshed manifest for depot {did} (GID {mid}) via provider")
        else:
            failed.append((did, gen_err or "unknown error"))
            logger.warning(f"[VerifyFlow] Provider refresh failed for depot {did}: {gen_err}")

    for did, (mid, _, m_bytes) in new_files.items():
        for m_dir in manifest_dirs:
            try:
                Path(m_dir).mkdir(parents=True, exist_ok=True)
                (Path(m_dir) / f"{did}_{mid}.manifest").write_bytes(m_bytes)
            except Exception as e:
                logger.debug(f"[VerifyFlow] Standalone write failed for {did}: {e}")

    if new_files:
        try:
            zp = Path(cached_zip_path)
            tmp_zip = zp.with_suffix(".tmp.zip")
            with zipfile.ZipFile(zp, "r") as zin:
                with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zout:
                    for item in zin.infolist():
                        fname = item.filename
                        # Match by depot-ID prefix: the zip may hold a GID file
                        # that differs from the GID recorded in local_gids
                        # (e.g. local_gids merged a newer standalone copy), in
                        # which case old_mid matching alone would leave a
                        # duplicate manifest for the same depot behind.
                        if fname.endswith(".manifest") and any(
                            fname.startswith(f"{did}_") for did in new_files
                        ):
                            continue
                        zout.writestr(item, zin.read(fname))
                    for did, (mid, _, m_bytes) in new_files.items():
                        zout.writestr(f"{did}_{mid}.manifest", m_bytes)
            tmp_zip.replace(zp)
            logger.info(f"[VerifyFlow] Rewrote cached bundle {zp.name} with {len(new_files)} refreshed manifest(s)")
        except Exception as e:
            logger.warning(f"[VerifyFlow] Bundle rewrite failed (standalone copies saved): {e}")

    # Remove replaced standalone copies so a stale {did}_{old}.manifest can
    # never shadow the refreshed one in a future merge (glob order is
    # nondeterministic).
    for did, (_, old_mid, _) in new_files.items():
        if not old_mid:
            continue
        for m_dir in manifest_dirs:
            try:
                stale_copy = Path(m_dir) / f"{did}_{old_mid}.manifest"
                if stale_copy.exists():
                    stale_copy.unlink()
            except Exception as e:
                logger.debug(f"[VerifyFlow] Stale standalone cleanup failed for {did}: {e}")

    return updated, failed


def resolve_live_gids(live_depots: Optional[Dict[str, Any]], branch: str) -> Dict[str, str]:
    """Resolve {depot_id: current_manifest_gid} from a live PICS depot map."""
    from utils.depot_utils import get_depot_manifest_gid

    out: Dict[str, str] = {}
    for did, dinfo in (live_depots or {}).items():
        try:
            gid = get_depot_manifest_gid(dinfo, branch=branch or "public")
        except Exception:
            gid = None
        if gid:
            out[str(did)] = str(gid)
    return out


@dataclass(frozen=True)
class VerifyPrompt:
    """One question the Verify session needs the UI to ask the user."""

    kind: str
    title: str
    message: str
    choices: Tuple[Tuple[str, Any], ...]
    default: Any = None
    severity: str = "information"


@dataclass
class VerifyOutcome:
    """Background-safe result of resolving a Verify request."""

    kind: str
    local_zip: str = ""
    live_gids: Dict[str, str] = field(default_factory=dict)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    refreshable: List[Dict[str, Any]] = field(default_factory=list)
    hubcap_needed: List[Tuple[str, str, str]] = field(default_factory=list)
    error: str = ""


class VerifySessionHost(Protocol):
    """The small UI surface the Verify session is allowed to touch."""

    def ask(self, prompt: VerifyPrompt) -> Any:
        """Show ``prompt`` and return the chosen value (None on close)."""
        ...

    def submit_local(self, local_zip: str, game_data: Dict[str, Any]) -> None:
        """Send the local bundle to the existing verify job path."""
        ...

    def download_full(self, game_data: Dict[str, Any]) -> None:
        """Use the classic full-manifest download path."""
        ...

    def cancel(self) -> None:
        """Restore the Verify button and forget the in-flight fetch."""
        ...

    def warn(self, title: str, message: str) -> None:
        """Show a non-blocking warning."""
        ...

    def run_async(self, work: Callable[[], Any], done: Callable[[Any], None]) -> None:
        """Run ``work`` off the GUI thread and call ``done`` on the GUI thread."""
        ...


def resolve_verify_outcome(app_id: str, branch: str, fpath: Any) -> VerifyOutcome:
    """Resolve a local verify bundle against live PICS and refresh what is stale.

    This is the background half of the Verify continuation: network lookups,
    tier selection and provider refresh. It never touches Qt, so the session
    can call it from its worker and tests can replace it with a fake.
    """
    app_id = str(app_id)
    branch = branch or "public"
    local_zip = str(fpath)

    if not Path(local_zip).exists():
        return VerifyOutcome(DOWNLOAD_FULL)

    local_gids = read_bundle_gids(fpath)
    live_depots, live_data = get_live_depots(
        app_id, extract_bundle_token(fpath) if local_gids else None
    )
    if not live_depots:
        return VerifyOutcome(OFFLINE, local_zip=local_zip)

    try:
        from managers.depot_key_manager import DepotKeyManager
        cached_keys = DepotKeyManager().get_depot_keys(app_id) or {}
    except Exception:
        cached_keys = {}

    decision, refreshable, hubcap_needed = decide_verify_source(
        app_id, branch, local_gids, live_depots, live_data, cached_keys
    )
    live_gids = resolve_live_gids(live_depots, branch)

    if decision == LOCAL_CURRENT:
        logger.info(
            f"[VerifyFlow] Local bundle 100% matches live PICS for AppID {app_id}; 0 fetch."
        )
        return VerifyOutcome(LOCAL, local_zip=local_zip, live_gids=live_gids)

    if decision == PROVIDER_REFRESH:
        names = ", ".join(
            f"{e.get('name') or e['depot_id']} [{e['depot_id']}]" for e in refreshable
        )
        logger.info(
            f"[VerifyFlow] Refreshing {len(refreshable)} stale depot(s) via provider: {names}"
        )
        _, failed = refresh_via_provider(app_id, branch, local_zip, refreshable)
        return VerifyOutcome(
            REFRESHED, local_zip=local_zip, failed=failed, live_gids=live_gids
        )

    if decision == HUBCAP_FULL:
        return VerifyOutcome(
            HUBCAP,
            local_zip=local_zip,
            refreshable=refreshable,
            hubcap_needed=hubcap_needed,
            live_gids=live_gids,
        )

    return VerifyOutcome(OFFLINE, local_zip=local_zip)


class VerifySession:
    """One Verify request, from its local bundle to job submission.

    The Library dialog used to keep the resolution result, the active prompt
    and the next tier in eight separate methods. Those transitions live here
    now. The session advertises one terminal action at a time through
    ``VerifySessionHost`` and owns every choice in between.

    ``host.run_async`` must run ``work`` off the GUI thread and deliver
    ``done`` on the GUI thread, so all state mutations stay on the GUI thread.
    ``resolver`` and ``refresher`` are injectable for hermetic tests.
    """

    def __init__(
        self,
        app_id: str,
        branch: str,
        name: str,
        game_data: Dict[str, Any],
        fpath: Any,
        host: VerifySessionHost,
        *,
        resolver: Optional[Callable[[str, str, str], VerifyOutcome]] = None,
        refresher: Optional[Callable[[str, str, str, List[Dict[str, Any]]], Any]] = None,
    ) -> None:
        self._app_id = str(app_id)
        self._branch = branch or "public"
        self._name = name
        self._game_data = game_data
        self._local_zip = str(fpath)
        self._host = host
        self._resolver = resolver or resolve_verify_outcome
        self._refresher = refresher or refresh_via_provider
        self._outcome: Optional[VerifyOutcome] = None
        self._finished = False

    def start(self) -> None:
        """Start the continuation, either by resolving or by fetching full."""
        if self._finished:
            return
        try:
            if not Path(self._local_zip).exists():
                logger.info(
                    f"[VerifyFlow] No local bundle for AppID {self._app_id}; fetching full manifest."
                )
                self._download_full()
                return
            self._resolve_async()
        except Exception as e:
            logger.error(
                f"[VerifyFlow] Could not start Verify for AppID {self._app_id}: {e}",
                exc_info=True,
            )
            self._cancel()

    def _download_full(self) -> None:
        if self._finished:
            return
        self._host.download_full(self._game_data)
        self._finished = True

    def _submit_local(self) -> None:
        if self._finished:
            return
        logger.info(f"[VerifyFlow] Verifying against local bundle: {self._local_zip}")
        self._host.submit_local(self._local_zip, self._game_data)
        self._finished = True

    def _resolve_async(self) -> None:
        if self._finished:
            return
        try:
            self._host.run_async(self._resolve_once, self._on_resolved)
        except Exception as e:
            logger.error(
                f"[VerifyFlow] Could not dispatch resolution for AppID {self._app_id}: {e}",
                exc_info=True,
            )
            self._cancel()

    def _resolve_once(self) -> VerifyOutcome:
        try:
            return self._resolver(self._app_id, self._branch, self._local_zip)
        except Exception as e:
            logger.error(
                f"[VerifyFlow] Resolution failed for AppID {self._app_id}: {e}",
                exc_info=True,
            )
            return VerifyOutcome(ERROR, error=str(e))

    def _on_resolved(self, outcome: VerifyOutcome) -> None:
        if self._finished:
            return
        try:
            self._outcome = outcome
            self._advance(outcome)
        except Exception as e:
            # The dialog may have closed while resolving; never strand the fetch.
            logger.debug(f"[VerifyFlow] Resolution continuation failed: {e}")
            self._cancel()

    def _advance(self, outcome: VerifyOutcome) -> None:
        kind = outcome.kind
        if kind == DOWNLOAD_FULL:
            self._download_full()
        elif kind == OFFLINE:
            self._ask_offline()
        elif kind == LOCAL:
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            self._submit_local()
        elif kind == REFRESHED:
            if not outcome.failed:
                self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
                self._submit_local()
            else:
                self._ask_refresh_failed()
        elif kind == HUBCAP:
            self._ask_hubcap()
        else:
            logger.error(
                f"[VerifyFlow] Resolution error for AppID {self._app_id}: "
                f"{outcome.error or '?'}"
            )
            try:
                self._host.warn(
                    "Verify Failed",
                    f"Could not resolve manifests for '{self._name}':\n"
                    f"{outcome.error or 'unknown error'}",
                )
            except Exception as e:
                logger.debug(f"[VerifyFlow] Could not show the resolution error: {e}")
            self._cancel()

    def _ask_offline(self) -> None:
        if self._outcome is None:
            self._cancel()
            return
        choice = self._host.ask(self._offline_prompt())
        if choice == "retry":
            logger.info(f"[VerifyFlow] Retrying live lookup for AppID {self._app_id}")
            self._resolve_async()
        elif choice == "local":
            logger.warning(
                f"[VerifyFlow] Offline verify for AppID {self._app_id} using possibly-stale local bundle"
            )
            self._game_data["_verify_offline_accepted"] = True
            self._submit_local()
        else:
            logger.info(f"[VerifyFlow] User cancelled offline verify for AppID {self._app_id}")
            self._cancel()

    def _ask_refresh_failed(self) -> None:
        outcome = self._outcome
        if outcome is None:
            self._cancel()
            return
        failed = outcome.failed or []
        failed_ids = [str(did) for did, _ in failed]
        failed_desc = ", ".join(f"{did} ({err})" for did, err in failed)
        logger.warning(f"[VerifyFlow] Provider refresh failed for: {failed_desc}")
        choice = self._host.ask(self._refresh_failed_prompt(failed_ids))
        if choice == "local":
            # Stash live GIDs minus the failed depots: the stage-2 live check
            # then guards everything we claimed, without nagging about the
            # depots the user explicitly accepted as stale.
            self._game_data["_verify_live_gids"] = {
                did: gid
                for did, gid in (outcome.live_gids or {}).items()
                if did not in failed_ids
            }
            self._submit_local()
        else:
            logger.info(
                f"[VerifyFlow] User cancelled verify for AppID {self._app_id} after refresh failure"
            )
            self._cancel()

    def _ask_hubcap(self) -> None:
        outcome = self._outcome
        if outcome is None:
            self._cancel()
            return
        choice = self._host.ask(self._hubcap_prompt(outcome))
        if choice == "fetch":
            logger.info(f"[VerifyFlow] User approved Hubcap full fetch for AppID {self._app_id}")
            # Stash live GIDs: the stage-2 live check then guards the Hubcap
            # bundle against ingestion lag before it is used for verification.
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            self._download_full()
        elif choice == "without":
            logger.info(
                f"[VerifyFlow] Verifying AppID {self._app_id} without "
                f"{len(outcome.hubcap_needed)} new depot(s)"
            )
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            if outcome.refreshable:
                self._refresh_async()
            else:
                self._submit_local()
        else:
            logger.info(
                f"[VerifyFlow] User cancelled verify for AppID {self._app_id} at Hubcap choice"
            )
            self._cancel()

    def _refresh_async(self) -> None:
        if self._finished:
            return
        try:
            self._host.run_async(self._refresh_once, self._on_refreshed)
        except Exception as e:
            logger.debug(f"[VerifyFlow] Could not dispatch best-effort refresh: {e}")
            self._cancel()

    def _refresh_once(self) -> None:
        outcome = self._outcome
        if outcome is None:
            return None
        try:
            self._refresher(
                self._app_id, self._branch, self._local_zip, outcome.refreshable
            )
        except Exception as e:
            logger.debug(f"[VerifyFlow] Best-effort refresh failed: {e}")
        return None

    def _on_refreshed(self, _result: Any) -> None:
        if self._finished:
            return
        self._submit_local()

    def _cancel(self) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            self._host.cancel()
        except Exception as e:
            logger.debug(f"[VerifyFlow] Could not cancel the fetch: {e}")

    def _offline_prompt(self) -> VerifyPrompt:
        return VerifyPrompt(
            kind=OFFLINE,
            title="Steam Servers Unreachable",
            message=(
                "Could not reach Steam PICS or SteamCMD to check for manifest updates, "
                "so ASSella cannot confirm your local manifests are the latest.\n\n"
                "You can retry, verify against your local manifests (files are "
                "checked against the cached version), or cancel."
            ),
            choices=(
                ("Retry", "retry"),
                ("Use Local Manifests", "local"),
                ("Cancel", "cancel"),
            ),
            default="local",
            severity="warning",
        )

    def _refresh_failed_prompt(self, failed_ids: List[str]) -> VerifyPrompt:
        return VerifyPrompt(
            kind=REFRESHED,
            title="Latest Manifests Unreachable",
            message=(
                "ASSella could not fetch the latest manifests for "
                f"{len(failed_ids)} depot(s) ({', '.join(failed_ids)}) "
                "from Steam CDN or Hubcap.\n\n"
                "You can verify against your local manifests instead, but files "
                "in those depots will be checked against the older version."
            ),
            choices=(("Verify With Local", "local"), ("Cancel", "cancel")),
            default="local",
            severity="warning",
        )

    def _hubcap_prompt(self, outcome: VerifyOutcome) -> VerifyPrompt:
        new_desc = ", ".join(
            f"{name or depot_id} [{depot_id}]"
            for depot_id, _, name in outcome.hubcap_needed
        )
        return VerifyPrompt(
            kind=HUBCAP,
            title="New Depots Need Hubcap Fetch",
            message=(
                f"'{self._name}' has {len(outcome.hubcap_needed)} new depot(s) "
                f"since your last fetch: {new_desc}.\n\n"
                "Their encryption keys are only available via a full Hubcap bundle "
                "download (uses daily Hubcap quota).\n\n"
                "How do you want to verify?"
            ),
            choices=(
                ("Download && Verify", "fetch"),
                ("Verify Without New Depots", "without"),
                ("Cancel", "cancel"),
            ),
            default="fetch",
            severity="question",
        )
