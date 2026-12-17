"""Authoritative manifest resolution for the Verify flow.

Verify must answer one question against *live* Steam data, never against the
24h update cache: do the local manifests match the current Steam PICS depot
GIDs? Tiers (cheapest first):

* ``LOCAL_CURRENT``  – 100% GID match, verify with the local bundle, 0 fetch.
* ``PROVIDER_REFRESH`` – stale GIDs but keys known: regenerate each manifest
  via ``generate_single_manifest`` (honours the user's manifest_provider
  setting and its own CDN/generator fallbacks), rewrite the bundle.
* ``KEY_BUNDLE_REQUIRED`` – brand-new depots (or stale depots) with no cached
  depot key: a bundle from the selected provider has to supply it. This may
  consume that provider's quota, so the caller asks the user first.
* ``OFFLINE`` – live PICS *and* the steamcmd fallback both failed: the caller
  offers Retry or Cancel. Verification never silently reuses a stale bundle.

Pinned builds resolve offline against their pinned snapshot bundle
(``resolve_pinned_verify_outcome``): installed identity is confirmed
against ACF / omega-jobspec GIDs and the read-only audit must produce a
result — any failure fails closed rather than falling through to live
manifests.

``VerifySession`` at the bottom owns the user-facing continuation (offline
retry, refresh-failure warning, the key-bundle choice) so callers only
render its prompts and submit the resulting bundle.
"""

import inspect
import json
import logging
import stat
import os
import re
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Tuple

logger = logging.getLogger(__name__)

LOCAL_CURRENT = "local_current"
PROVIDER_REFRESH = "provider_refresh"
KEY_BUNDLE_REQUIRED = "key_bundle_required"
OFFLINE = "offline"

# Backwards-compatible names for the two decisions above. New code should use
# the provider-neutral names; the aliases keep older imports and tests working.
HUBCAP_FULL = KEY_BUNDLE_REQUIRED

# Outcomes of the background resolution; the session turns them into the next
# user-visible step. Kept separate from the policy constants above because one
# policy can produce more than one continuation (refresh success/failure).
LOCAL = "local"
VERSION_CHOICE = "version_choice"
INSTALLED = "installed"
REFRESHED = "refreshed"
PINNED = "pinned"
KEY_BUNDLE = "key_bundle"
HUBCAP = KEY_BUNDLE
ERROR = "error"


def _has_usable_key(keys: Dict[str, str], depot_id: str) -> bool:
    """True only for a real 64-hex AES key, never a placeholder."""
    from utils.lua_parsing import is_placeholder_key, is_real_key

    value = keys.get(depot_id)
    return bool(is_real_key(value) and not is_placeholder_key(value))


def read_bundle_gids(zip_path: Any) -> Dict[str, str]:
    """Read manifest GIDs from the bundle itself, rejecting ambiguous depots."""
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
                    if parts[0] in local and local[parts[0]] != parts[1]:
                        logger.warning("[VerifyFlow] Conflicting bundle manifests for depot %s", parts[0])
                        return {}
                    local[parts[0]] = parts[1]
    except Exception as e:
        logger.warning(f"[VerifyFlow] Failed to parse cached bundle {zp}: {e}")
        return {}

    return local


def read_bundle_keys(zip_path: Any) -> Dict[str, str]:
    """Read live depot AES keys from a bundle's LUA, ignoring sentinels.

    A current manifest-only bundle has no LUA and therefore no keys; callers
    must fall back to the cached key store. Lua bundles can still be verified
    when the cache is empty because ``ProcessZipTask`` parses these keys.

    Only the first LUA member is read, matching ``ProcessZipTask``: a key in a
    later LUA member would never reach the downloader and must not make the
    bundle look locally usable.
    """
    keys: Dict[str, str] = {}
    try:
        from utils.lua_parsing import is_placeholder_key, is_real_key, iter_live_matches
        from utils.steam_manifest import tolerant_read_zip_member

        zp = Path(zip_path)
        if not zp.exists():
            return keys
        with zipfile.ZipFile(zp, "r") as zr:
            lua_files = [name for name in zr.namelist() if name.endswith(".lua")]
            if not lua_files:
                return keys
            text = tolerant_read_zip_member(
                zr, lua_files[0], zip_path=zp
            ).decode("utf-8", errors="ignore")
            for match in iter_live_matches(
                text,
                r'addappid\(\s*(\d+)\s*(?:,\s*\d+)?\s*,\s*["\']([^"\']+)["\']',
            ):
                did, key = match.group(1), match.group(2)
                if is_real_key(key) and not is_placeholder_key(key):
                    keys[did] = key
    except Exception as e:
        logger.warning("[VerifyFlow] Failed to parse bundle keys from %s: %s", zip_path, e)
        return {}
    return keys


def _bundle_source_label(zip_path: Any) -> str:
    """Name the provider that actually supplied a cached bundle, if known."""
    try:
        from core.manifest_provider import get_provider_label, read_bundle_provenance
        prov = read_bundle_provenance(zip_path)
        pid = str(prov.get("provider") or "").strip()
        if pid:
            return get_provider_label(pid, full=True)
    except Exception as e:
        logger.debug(f"[VerifyFlow] Could not read bundle provenance: {e}")
    return "the local bundle"


def _generator_source_label() -> str:
    """Name the configured manifest generator(s), not a hardcoded Hubcap."""
    try:
        from core.manifest_provider import get_manifest_generator_label
        return get_manifest_generator_label()
    except Exception:
        return "the configured manifest provider"


def read_installed_gids(app_id: str, install_path: Optional[str]) -> Dict[str, str]:
    """Prefer per-install committed records over historical cache filenames."""
    try:
        from core.tasks.depot_reconcile import read_depot_file, recorded_gids
        from utils.helpers import get_base_path

        if install_path:
            metadata = _verify_metadata(install_path)
            meta = metadata or {}
            if meta.get("appid") and str(meta["appid"]) != str(app_id):
                return {}
            recorded = recorded_gids(meta)
            if "installed_manifests" in meta:
                return recorded
            config = json.loads(_read_depot_state(install_path, "depot.json") or b"{}")
            depots = config.get("depots") or {}
            selected = meta.get("selected_depots_list") or list(depots)
            if depots and selected and all(str(d) in depots for d in selected):
                if any(depots[str(d)].get("installing") is not None for d in selected):
                    return {}
                return recorded_gids({
                    "selected_depots_list": selected,
                    "installed_manifests": {d: info["manifest_id"] for d, info in depots.items()},
                })
            if depots:
                return {}
            ddm = _legacy_ddm_gids(install_path, meta)
            if ddm or metadata is None:
                return ddm  # Corrupt metadata cannot fall back to cache filenames.
        saved = read_depot_file(Path(get_base_path()) / "depots" / f"{app_id}.depot")
        if not install_path:
            return saved
        # Legacy DDM: cache mtimes do not establish the installed version. A
        # global AppID record cannot disambiguate two copies in different libraries.
        candidates = {}
        for dirname in (".DepotDownloader", ".depotdownloader"):
            directory = Path(install_path) / dirname
            if not directory.exists():
                continue
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for name in os.listdir(fd):
                    match = re.fullmatch(r"([1-9][0-9]*)_([1-9][0-9]*)\.manifest", name)
                    if match:
                        candidates.setdefault(match[1], set()).add(match[2])
            finally:
                os.close(fd)
            break
        scope = meta.get("selected_depots_list") or list(saved) or list(candidates)
        if any(len(candidates.get(str(d), ())) != 1 for d in scope):
            return {}
        return {str(d): next(iter(candidates[str(d)])) for d in scope}
    except Exception as e:
        logger.debug(f"[VerifyFlow] Could not read installed manifests for {app_id}: {e}")
        return {}


def ensure_bundle_zip(app_id: str, branch: str, install_path: Optional[str], gids: Dict[str, str]) -> Optional[str]:
    """Create a manifest-only bundle from installed .DepotDownloader files if needed."""
    try:
        from core import morrenus_api
        zip_path = Path(morrenus_api.get_manifest_zip_path(app_id, branch))
    except Exception as e:
        logger.debug(f"[VerifyFlow] Could not resolve bundle path for {app_id}: {e}")
        return None
    if zip_path.exists():
        return str(zip_path)
    if not install_path:
        return None
    try:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=zip_path.parent) as tmpdir:
            tmp = Path(tmpdir) / "bundle.zip"
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for did, mid in (gids or {}).items():
                    if not str(did).isdigit() or not str(mid).isdigit():
                        return None
                    name = f"{did}_{mid}.manifest"
                    data = _read_depot_state(install_path, name)
                    if data is not None:
                        zf.writestr(name, data)
                if not zf.namelist():
                    return None
            tmp.replace(zip_path)
        logger.info(f"[VerifyFlow] Built manifest-only bundle {zip_path.name} from installed manifests")
        return str(zip_path)
    except Exception as e:
        logger.warning(f"[VerifyFlow] Could not build bundle zip for {app_id}: {e}")
        return None


def _target_entries(
    target_ids: List[str], live_gids: Dict[str, str], local_gids: Dict[str, str]
) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for did in target_ids:
        gid = str(live_gids.get(did) or "")
        if not gid:
            continue
        entries.append({
            "depot_id": did,
            "cached_manifest_id": str(local_gids.get(did) or ""),
            "current_manifest_id": gid,
            "name": f"Depot {did}",
        })
    return entries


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


def get_live_depots(app_id: str, app_token: Optional[str] = None, *, proxy_url=None, require_proxy=False) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Live depot map via PICS with steamcmd fallback (force_refresh=True).

    Returns (depots, full_data). Both empty on total failure (OFFLINE).
    """
    try:
        from core.steam_api import get_depot_info_from_api
        route = dict(proxy_url=proxy_url, require_proxy=require_proxy) if proxy_url or require_proxy else {}
        data = get_depot_info_from_api(str(app_id), app_token, force_refresh=True, **route)
        if isinstance(data, dict) and isinstance(data.get("depots"), dict) and data["depots"]:
            return data["depots"], data
        logger.warning(f"[VerifyFlow] Live PICS+steamcmd returned no depots for AppID {app_id}")
    except Exception as e:
        logger.warning(f"[VerifyFlow] Live depot lookup failed for AppID {app_id}: {type(e).__name__}")
    return {}, {}



def refresh_via_provider(
    app_id: str,
    branch: str,
    cached_zip_path: Any,
    refresh_list: List[Dict[str, Any]],
    key_lookup: Optional[Callable[[str], Optional[str]]] = None,
    generate_fn: Optional[Callable[..., Tuple[Optional[bytes], Optional[str]]]] = None,
    manifest_dirs: Optional[List[Any]] = None,
    *,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Regenerate stale manifests via the user's provider and rewrite the bundle.

    Returns (updated_depot_ids, failed[(depot_id, error)]). Successful
    manifests are written to the standalone dirs AND spliced into the cached
    zip (old GID files replaced), mirroring manifest_fetcher.
    """
    from core import manifest_provider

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
        # Durable base cache is the primary write target; the fixed shared
        # temp dir stays only as the last fallback (explicit caller-provided
        # manifest_dirs above are unchanged).
        manifest_dirs = []
        if base is not None:
            manifest_dirs.append(base / "manifests")
        manifest_dirs.append(Path(tempfile.gettempdir()) / "mistwalker_manifests")

    updated: List[str] = []
    failed: List[Tuple[str, str]] = []
    new_files: Dict[str, Tuple[str, str, bytes]] = {}

    if generate_fn is None:
        meta_by_depot = {
            str(entry["depot_id"]): (
                str(entry["current_manifest_id"]),
                str(entry.get("cached_manifest_id") or ""),
            )
            for entry in refresh_list
        }
        succeeded: Dict[str, bytes] = {}
        batch_failed: List[Tuple[str, str]] = []

        # Rust-first: one batched `omega_factor manifest` fetch (no depotkeys
        # passed — keys stay local for the Python-side filename decryption,
        # whose normalized output is what the bundle splice expects).
        # Depots it cannot serve fall through to the provider batch below.
        from utils.manifest_resolver import cached_target_manifest

        targets = []
        for entry in refresh_list:
            try:
                did, gid = str(entry["depot_id"]), str(entry["current_manifest_id"])
                cached = cached_target_manifest(did, gid)
                if cached:
                    succeeded[did] = cached
                else:
                    targets.append((int(did), int(gid)))
            except (TypeError, ValueError, KeyError) as e:
                logger.debug(f"[VerifyFlow] Skipping unparseable refresh entry: {e}")
                continue
        if targets:
            try:
                from core.at0m import unpack_and_process_manifest
                from core.omega_query import omega_manifest as _omega_manifest

                with tempfile.TemporaryDirectory() as tmpdir:
                    res = _omega_manifest(
                        app_id,
                        targets,
                        out_dir=tmpdir,
                        branch=branch or "public",
                        proxy=proxy_url,
                        require_proxy=require_proxy,
                    )
                    if res.error_kind == "proxy_rejected":
                        logger.warning(
                            "[VerifyFlow] omega manifest fetch refused "
                            "(proxy route rejected); skipping provider refresh."
                        )
                        return (
                            [],
                            [
                                (str(entry["depot_id"]), "omega manifest proxy route rejected")
                                for entry in refresh_list
                            ],
                        )
                    if res.ok and isinstance(res.data, dict):
                        entries = {}
                        for omega_entry in res.data.get("manifests") or []:
                            if isinstance(omega_entry, dict):
                                try:
                                    entries_key = (
                                        int(omega_entry.get("depot_id")),
                                        int(omega_entry.get("manifest_id")),
                                    )
                                except (TypeError, ValueError):
                                    continue
                                entries[entries_key] = omega_entry
                        for entry in refresh_list:
                            did = str(entry["depot_id"])
                            if did in succeeded:
                                continue
                            try:
                                target_key = (
                                    int(entry["depot_id"]),
                                    int(entry["current_manifest_id"]),
                                )
                            except (TypeError, ValueError, KeyError) as e:
                                logger.debug(f"[VerifyFlow] Skipping unparseable refresh entry: {e}")
                                continue
                            omega_entry = entries.get(target_key)
                            if omega_entry is None:
                                continue
                            key = key_lookup(did)
                            if not key:
                                # Never hand encrypted bytes onward; the
                                # provider batch handles keyless depots.
                                continue
                            try:
                                file_bytes = Path(omega_entry["path"]).read_bytes()
                                processed = unpack_and_process_manifest(
                                    file_bytes, depot_key=key
                                )
                            except Exception as e:
                                logger.debug(
                                    f"[VerifyFlow] omega manifest depot {did} read/decrypt failed: {e}"
                                )
                                continue
                            if processed:
                                succeeded[did] = processed
                    else:
                        logger.debug(
                            f"[VerifyFlow] omega manifest fetch miss "
                            f"kind={res.error_kind} detail={res.detail}; "
                            "falling back to provider batch."
                        )
            except Exception as e:
                logger.debug(f"[VerifyFlow] omega manifest fetch failed: {e}")

        remaining_items = [
            (
                str(entry["depot_id"]),
                str(entry["current_manifest_id"]),
                key_lookup(str(entry["depot_id"])),
            )
            for entry in refresh_list
            if str(entry["depot_id"]) not in succeeded
        ]
        if remaining_items:
            batch_succeeded, batch_failed = manifest_provider.generate_manifests_batch(
                remaining_items, proxy_url=proxy_url, require_proxy=require_proxy
            )
            succeeded.update(batch_succeeded)
        for did, raw_bytes in succeeded.items():
            mid, old_mid = meta_by_depot[did]
            new_files[did] = (mid, old_mid, raw_bytes)
            updated.append(did)
            logger.info(f"[VerifyFlow] Refreshed manifest for depot {did} (GID {mid}) via provider")
        for did, gen_err in batch_failed:
            failed.append((did, gen_err))
            logger.warning(f"[VerifyFlow] Provider refresh failed for depot {did}: {gen_err}")
    else:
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
            zp.parent.mkdir(parents=True, exist_ok=True)
            if not zp.exists():
                with zipfile.ZipFile(zp, "w"):
                    pass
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
            failed.extend((did, f"Bundle rewrite failed: {e}") for did in new_files)
            updated.clear()
            return updated, failed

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
    """One question the Verify session needs the UI to ask the user.

    ``items`` is empty for ordinary choice prompts. For audit-findings
    prompts it carries checklist rows ``(path, size_bytes, category,
    depot_id)`` with category in {"missing", "modified", "symlink"};
    hosts exposing ``ask_findings`` render those as checkboxes instead
    of the plain choice buttons.
    """

    kind: str
    title: str
    message: str
    choices: Tuple[Tuple[str, Any], ...]
    default: Any = None
    severity: str = "information"
    items: Tuple[Tuple[str, int, str, str], ...] = ()


def _dedup_preserve_order(items) -> Tuple[str, ...]:
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


@dataclass(frozen=True)
class VerifyAuditResult:
    """Read-only audit findings from ``omega_verify`` (no files touched)."""

    intact: bool
    total_files: int
    ok_files: int
    verified_bytes: int
    missing: Tuple[str, ...] = ()
    size_mismatch: Tuple[str, ...] = ()
    corrupt: Tuple[str, ...] = ()
    symlink_mismatch: Tuple[str, ...] = ()
    # Per-depot attribution reconstructed from the extracted target
    # manifests (the Rust report is flat). Empty when intact/unavailable;
    # depots present with empty tuples are intact targets.
    missing_by_depot: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    size_mismatch_by_depot: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    corrupt_by_depot: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    symlink_mismatch_by_depot: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    # Manifest size per affected path (from the attributed depot's
    # manifest); paths unattributed anywhere are omitted.
    file_sizes: Mapping[str, int] = field(default_factory=dict)

    def missing_files_by_depot(self) -> Dict[str, Tuple[str, ...]]:
        return {
            did: _dedup_preserve_order(paths)
            for did, paths in self.missing_by_depot.items()
        }

    def affected_files_by_depot(self) -> Dict[str, Tuple[str, ...]]:
        keys: List[str] = []
        for source in (
            self.missing_by_depot,
            self.size_mismatch_by_depot,
            self.corrupt_by_depot,
            self.symlink_mismatch_by_depot,
        ):
            for did in source:
                if did not in keys:
                    keys.append(did)
        return {
            did: _dedup_preserve_order(
                (
                    *self.missing_by_depot.get(did, ()),
                    *self.size_mismatch_by_depot.get(did, ()),
                    *self.corrupt_by_depot.get(did, ()),
                    *self.symlink_mismatch_by_depot.get(did, ()),
                )
            )
            for did in keys
        }

    @property
    def modified_or_corrupt(self) -> Tuple[str, ...]:
        return _dedup_preserve_order(
            (*self.size_mismatch, *self.corrupt, *self.symlink_mismatch)
        )

    @property
    def all_affected(self) -> Tuple[str, ...]:
        return _dedup_preserve_order((*self.missing, *self.modified_or_corrupt))


@dataclass
class VerifyOutcome:
    """Background-safe result of resolving a Verify request."""

    kind: str
    local_zip: str = ""
    live_gids: Dict[str, str] = field(default_factory=dict)
    target_gids: Dict[str, str] = field(default_factory=dict)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    hubcap_needed: List[Tuple[str, str, str]] = field(default_factory=list)
    source_label: str = ""
    error: str = ""
    installed_build: str = ""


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


def resolve_verify_outcome(
    app_id: str,
    branch: str,
    fpath: Any,
    install_path: Optional[str] = None,
    proxy_url: Optional[str] = None,
    require_proxy: bool = False,
    *,
    check_version: bool = False,
) -> VerifyOutcome:
    """Resolve a verify bundle against live PICS and refresh missing manifests.

    Target depots come from the installed .depot file / .DepotDownloader
    manifests when available. A missing or Lua-only bundle is rebuilt into a
    manifest-only zip with the configured provider, so Verify no longer has to
    fall back to a full bundle download. The user is asked only when a depot
    key is genuinely missing.
    """
    app_id = str(app_id)
    branch = branch or "public"
    local_zip = str(fpath)
    zip_exists = Path(local_zip).exists()

    installed_gids = read_installed_gids(app_id, install_path)
    if not installed_gids:
        return VerifyOutcome(
            ERROR,
            local_zip=local_zip,
            error="Cannot determine the installed depot selection.",
        )

    token = extract_bundle_token(fpath) if zip_exists else None
    if not token:
        try:
            from managers.depot_key_manager import DepotKeyManager
            token = DepotKeyManager().get_app_token(app_id)
        except Exception:
            token = None

    route = dict(proxy_url=proxy_url, require_proxy=require_proxy) if proxy_url or require_proxy else {}
    live_depots, live_data = get_live_depots(app_id, token, **route)
    if not live_depots:
        return VerifyOutcome(
            OFFLINE, local_zip=local_zip, source_label=_bundle_source_label(fpath)
        )

    try:
        from managers.depot_key_manager import DepotKeyManager
        cached_keys = DepotKeyManager().get_depot_keys(app_id) or {}
    except Exception:
        cached_keys = {}

    live_gids = resolve_live_gids(live_depots, branch)
    if not live_gids:
        return VerifyOutcome(
            OFFLINE, local_zip=local_zip, source_label=_bundle_source_label(fpath)
        )

    if check_version and any(live_gids.get(did) != gid for did, gid in installed_gids.items()):
        # Ask before replacing a potentially useful old bundle or fetching new content.
        return VerifyOutcome(VERSION_CHOICE, local_zip=local_zip, target_gids=installed_gids,
                             live_gids=live_gids)

    zip_gids = read_bundle_gids(fpath) if zip_exists else {}

    # A missing cache can still be rebuilt from the installed .DepotDownloader
    # manifests. That is enough to verify and avoids a full bundle download.
    if not zip_exists and installed_gids:
        built = ensure_bundle_zip(app_id, branch, install_path, installed_gids)
        if built:
            local_zip = built
            zip_exists = True
            zip_gids = read_bundle_gids(local_zip)

    target_ids = list(installed_gids)
    unresolved = sorted(did for did in target_ids if did not in live_gids)
    if unresolved:
        return VerifyOutcome(ERROR, local_zip=local_zip,
                             error="No live manifest for installed depot(s): " + ", ".join(unresolved))
    target_gids = {did: live_gids[did] for did in target_ids}
    entries = _target_entries(target_ids, live_gids, installed_gids)
    if not entries:
        return VerifyOutcome(
            ERROR,
            local_zip=local_zip,
            live_gids=live_gids,
            source_label=_bundle_source_label(fpath),
            error=f"No live Steam depot manifests found for AppID {app_id} on branch {branch}.",
        )

    # The cached zip is only authoritative when every target depot carries the
    # live GID. Lua-only bundles therefore refresh their manifests, which keeps
    # ProcessZipTask from reusing the LUA GIDs as if they were live.
    covered = bool(zip_exists and zip_gids) and all(
        zip_gids.get(e["depot_id"]) == e["current_manifest_id"] for e in entries
    )
    if covered:
        # A manifest-only bundle carries no keys of its own. If the cached key
        # store is also empty, ProcessZipTask cannot rebuild the depot map and
        # the job would die later with "No Depots Found". Fail here instead,
        # before submitting a verify that cannot run.
        bundle_keys = read_bundle_keys(local_zip)
        covered_missing_keys = []
        for e in entries:
            did = e["depot_id"]
            if _has_usable_key(bundle_keys, did) or _has_usable_key(cached_keys, did):
                continue
            covered_missing_keys.append(
                (did, e["current_manifest_id"], e["name"])
            )
        if covered_missing_keys:
            logger.warning(
                "[VerifyFlow] Bundle covers %s live depot(s) for AppID %s but no depot key is available for %s",
                len(entries), app_id, covered_missing_keys,
            )
            return VerifyOutcome(
                KEY_BUNDLE,
                local_zip=local_zip,
                live_gids=live_gids,
                target_gids=target_gids,
                hubcap_needed=covered_missing_keys,
                source_label=_generator_source_label(),
            )
        logger.info(
            f"[VerifyFlow] Bundle covers {len(entries)} live depot(s) for AppID {app_id}; 0 fetch."
        )
        return VerifyOutcome(
            LOCAL,
            local_zip=local_zip,
            live_gids=live_gids,
            target_gids=target_gids,
            source_label=_bundle_source_label(local_zip),
        )

    missing_keys = [
        (e["depot_id"], e["current_manifest_id"], e["name"])
        for e in entries if not _has_usable_key(cached_keys, e["depot_id"])
    ]
    refreshable = [
        e for e in entries if _has_usable_key(cached_keys, e["depot_id"])
    ]
    if missing_keys:
        return VerifyOutcome(
            KEY_BUNDLE,
            local_zip=local_zip,
            live_gids=live_gids,
            target_gids=target_gids,
            hubcap_needed=missing_keys,
            source_label=_generator_source_label(),
        )

    names = ", ".join("Depot " + str(e["depot_id"]) for e in refreshable)
    logger.info(
        f"[VerifyFlow] Refreshing {len(refreshable)} depot manifest(s) for AppID {app_id}: {names}"
    )
    _, failed = refresh_via_provider(
        app_id, branch, local_zip, refreshable,
        proxy_url=proxy_url, require_proxy=require_proxy,
    )
    return VerifyOutcome(
        REFRESHED,
        target_gids=target_gids,
        local_zip=local_zip,
        failed=failed,
        live_gids=live_gids,
        source_label=_generator_source_label(),
    )


def _audit_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _manifest_path_sizes(manifest_path, keys, did, app_id) -> Dict[str, int]:
    """Normalized path -> manifest size for one extracted manifest ({} on failure)."""
    try:
        from steam.core.manifest import DepotManifest

        dm = DepotManifest(Path(manifest_path).read_bytes())
        if dm.filenames_encrypted:
            key_hex = keys.get(did)
            if not key_hex:
                logger.debug(
                    f"[VerifyFlow] Audit manifest for depot {did} (AppID {app_id}) "
                    "has encrypted filenames but no depot key; cannot attribute findings"
                )
                return {}
            try:
                dm.decrypt_filenames(bytes.fromhex(key_hex))
            except Exception as e:
                logger.debug(
                    f"[VerifyFlow] Audit filename decrypt failed for depot {did} "
                    f"(AppID {app_id}): {e}"
                )
                return {}
        sizes: Dict[str, int] = {}
        for f in dm.iter_files():
            path = str(f.filename_raw).rstrip("\x00").replace("\\", "/")
            try:
                sizes[path] = int(f.size or 0)
            except Exception as size_err:
                logger.debug(
                    f"[VerifyFlow] Audit manifest size unreadable for {path!r} "
                    f"(depot {did}, AppID {app_id}): {size_err}"
                )
                sizes[path] = 0
        return sizes
    except Exception as e:
        logger.debug(
            f"[VerifyFlow] Audit manifest parse failed for depot {did} (AppID {app_id}): {e}"
        )
        return {}


def _audit_strs(value) -> Tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return ()


def _read_depot_state(install_path, name):
    """Read a private cache member without following directory or leaf symlinks."""
    for dirname in (".DepotDownloader", ".depotdownloader"):
        try:
            directory = os.open(Path(install_path) / dirname, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            logger.debug("[VerifyFlow] No local %s in %s", name, dirname)
            return None
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("unsafe depot state file")
            limit = 128 * 1024 * 1024 if name == "depot.json" else 512 * 1024 * 1024
            if name == "depot.config":
                limit = 1024 * 1024
            if info.st_size > limit:
                raise ValueError("oversized depot state file")
            data = fh.read(info.st_size + 1)
            if len(data) != info.st_size:
                raise ValueError("depot state changed during read")
            return data
    return None


def _legacy_ddm_gids(install_path, meta):
    from core.tasks.depot_reconcile import ddm_installed_gids

    raw = _read_depot_state(install_path, "depot.config")
    return ddm_installed_gids(raw, meta.get("selected_depots_list")) if raw is not None else {}


def _verify_metadata(install_path):
    raw = _read_depot_state(install_path, "metadata.json")
    if raw is None:
        return {}
    try:
        meta = json.loads(raw)
        if isinstance(meta, dict):
            return meta
    except ValueError as exc:
        logger.debug("[VerifyFlow] Invalid metadata.json: %s", exc)
    return None


def _installed_outcome(app_id, install_path, local_zip):
    try:
        return _snapshot_installed(app_id, install_path, local_zip)
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        logger.debug("[VerifyFlow] Installed snapshot unavailable: %s", exc)
        return VerifyOutcome(ERROR, error="Cannot read the installed manifests or save the verification snapshot.")


def _snapshot_installed(app_id, install_path, local_zip):
    """Snapshot exactly the installed manifests without overwriting the live bundle."""
    import hashlib
    from utils.manifest_resolver import validate_manifest_identity

    targets = read_installed_gids(app_id, install_path)
    if not targets or not install_path or not str(app_id).isdigit():
        return VerifyOutcome(ERROR, error="Cannot confirm the installed depot selection.")
    if not all(n.isdecimal() and 0 < int(n) < 2**64 for pair in targets.items() for n in pair):
        return VerifyOutcome(ERROR, error="Invalid installed depot identity.")
    meta = _verify_metadata(install_path) or {}
    identity = json.dumps([str(Path(install_path).resolve()), targets], sort_keys=True).encode()
    cache = Path(local_zip).parent / "installed" / hashlib.sha256(identity).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / f"accela_fetch_{app_id}.zip"
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        staging = Path(tmp) / dest.name
        with zipfile.ZipFile(staging, "w") as archive:
            for did, gid in targets.items():
                name = f"{did}_{gid}.manifest"
                raw = _read_depot_state(install_path, name)
                if raw is None and Path(local_zip).is_file():
                    with zipfile.ZipFile(local_zip) as bundle:
                        if bundle.namelist().count(name) == 1:
                            raw = bundle.read(name)
                if not raw or not validate_manifest_identity(
                    raw, expected_depot_id=did, expected_manifest_id=gid
                ).valid:
                    return VerifyOutcome(ERROR, error=f"Installed manifest {name} unavailable or invalid. "
                                         "Use Update & Verify to install the current version.")
                archive.writestr(name, raw)
        staging.replace(dest)
    return VerifyOutcome(INSTALLED, local_zip=str(dest), target_gids=targets,
                         installed_build=str(meta.get("buildid") or ""))


def run_readonly_verify_audit(
    app_id,
    install_path,
    local_zip,
    target_gids,
    *,
    cancel_event=None,
    on_progress=None,
) -> Optional[VerifyAuditResult]:
    """Run the Rust read-only verify audit; ``None`` when unavailable.

    Never raises for expected failures (missing state/manifests, binary
    or proxy problems, unexpected errors): every failure path logs at
    debug level and returns ``None`` so callers fall through to the
    normal verify launch. ``target_gids`` is a Mapping depot_id -> gid
    (as on ``VerifyOutcome.target_gids``). ``on_progress``, when given, is
    forwarded to :func:`omega_verify` for live progress (it runs on the
    omega reader thread; its exceptions never fail the audit).
    """
    try:
        if not install_path or not Path(install_path).is_dir():
            logger.debug(f"[VerifyFlow] Audit skipped for AppID {app_id}: no install dir")
            return None
        if not local_zip or not Path(local_zip).is_file():
            logger.debug(f"[VerifyFlow] Audit skipped for AppID {app_id}: no local bundle")
            return None
        if not target_gids:
            logger.debug(f"[VerifyFlow] Audit skipped for AppID {app_id}: no target depots")
            return None

        from core.omega_query import omega_verify

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            targets = [(str(did), str(gid)) for did, gid in target_gids.items()]
            if any(not did.isdigit() or not gid.isdigit() for did, gid in targets):
                logger.debug(
                    f"[VerifyFlow] Audit skipped for AppID {app_id}: "
                    "non-numeric depot/gid targets"
                )
                return None
            manifest_files = []
            with zipfile.ZipFile(local_zip) as zf:
                members = {}
                for entry in zf.infolist():
                    base = entry.filename.rsplit("/", 1)[-1]
                    if base.endswith(".manifest"):
                        if base in members:
                            raise ValueError("duplicate manifest in audit bundle")
                        members[base] = entry
                for did, gid in targets:
                    member = f"{did}_{gid}.manifest"
                    data = zf.read(members[member]) if member in members else _read_depot_state(install_path, member)
                    if data is None:
                        logger.debug(
                            f"[VerifyFlow] Audit unavailable for AppID {app_id}: "
                            f"manifest {member} not in bundle or .DepotDownloader"
                        )
                        return None
                    dest = tmp / member
                    dest.write_bytes(data)
                    manifest_files.append(str(dest))

            keys: Dict[str, str] = {}
            keys.update(read_bundle_keys(local_zip))
            try:
                from managers.depot_key_manager import DepotKeyManager

                keys.update(DepotKeyManager().get_depot_keys(str(app_id)) or {})
            except Exception as e:
                logger.debug(f"[VerifyFlow] Audit depot-key load failed for AppID {app_id}: {e}")

            kw = {}
            key_lines = [
                f"{did};{keys[did]}\n" for did, _gid in targets if keys.get(did)
            ]
            if key_lines:
                depotkeys_path = tmp / "depotkeys.txt"
                fd = os.open(
                    str(depotkeys_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
                )
                try:
                    os.write(fd, "".join(key_lines).encode("utf-8"))
                finally:
                    os.close(fd)
                kw["depotkeys_file"] = str(depotkeys_path)

            res = omega_verify(
                install_path,
                [did for did, _gid in targets],
                manifest_files=manifest_files,
                cancel_event=cancel_event,
                timeout=600,
                on_progress=on_progress,
                **kw,
            )
            if not (res.ok and isinstance(res.data, dict) and "intact" in res.data):
                logger.debug(
                    f"[VerifyFlow] Audit miss for AppID {app_id} "
                    f"kind={getattr(res, 'error_kind', None)} "
                    f"detail={getattr(res, 'detail', '')}"
                )
                return None
            data = res.data
            intact = bool(data["intact"])
            flat = {
                "missing": _audit_strs(data.get("missing")),
                "size_mismatch": _audit_strs(data.get("size_mismatch")),
                "corrupt": _audit_strs(data.get("corrupt")),
                "symlink_mismatch": _audit_strs(data.get("symlink_mismatch")),
            }
            by_depot = {name: {} for name in flat}
            file_sizes: Dict[str, int] = {}
            if not intact:
                # Only the worker knows durable overlay precedence and physical aliases.
                # Older workers provide flat findings, so retain their manifest fallback.
                owners = data.get("finding_depots")
                path_sizes = {
                    did: _manifest_path_sizes(mpath, keys, did, app_id)
                    for (did, _gid), mpath in zip(targets, manifest_files)
                }
                for name, paths in flat.items():
                    attributed = {did: [] for did, _gid in targets}
                    for path in paths:
                        if owners is not None:
                            owner = str(owners.get(path))
                            if owner not in attributed:
                                raise ValueError("audit finding has no valid owner")
                            attributed[owner].append(path)
                            file_sizes[path] = path_sizes[owner].get(path, 0)
                            continue
                        matches = [
                            did for did, _gid in targets if path in path_sizes[did]
                        ]
                        if matches:
                            attributed[matches[-1]].append(path)
                            file_sizes[path] = path_sizes[matches[-1]].get(path, 0)
                        else:
                            logger.debug(
                                f"[VerifyFlow] Audit path {path!r} not in any target "
                                f"manifest for AppID {app_id}; attributing to all depots"
                            )
                            for did, _gid in targets:
                                attributed[did].append(path)
                    by_depot[name] = {
                        did: tuple(items) for did, items in attributed.items()
                    }
            return VerifyAuditResult(
                intact=intact,
                total_files=_audit_int(data.get("total_files")),
                ok_files=_audit_int(data.get("ok_files")),
                verified_bytes=_audit_int(data.get("verified_bytes")),
                missing=flat["missing"],
                size_mismatch=flat["size_mismatch"],
                corrupt=flat["corrupt"],
                symlink_mismatch=flat["symlink_mismatch"],
                missing_by_depot=by_depot["missing"],
                size_mismatch_by_depot=by_depot["size_mismatch"],
                corrupt_by_depot=by_depot["corrupt"],
                symlink_mismatch_by_depot=by_depot["symlink_mismatch"],
                file_sizes=file_sizes,
            )
    except Exception as e:
        logger.debug(f"[VerifyFlow] Read-only verify audit failed for AppID {app_id}: {e}")
        return None


def read_snapshot_zip_gids(zip_path) -> Dict[str, str]:
    """Map depot_id -> manifest GID from a pinned snapshot bundle's members.

    Members are matched by basename (``{did}_{gid}.manifest``). Ambiguous,
    missing/unreadable/non-zip input yields ``{}``
    (the caller fails closed); never raises.
    """
    try:
        if not zip_path or not Path(zip_path).is_file():
            return {}
        gids: Dict[str, str] = {}
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                base = name.rsplit("/", 1)[-1]
                m = re.match(r"^(\d+)_(\d+)\.manifest$", base)
                if m:
                    if m.group(1) in gids:
                        return {}
                    gids[m.group(1)] = m.group(2)
        return gids
    except Exception as e:
        logger.debug(f"[VerifyFlow] Pinned snapshot zip unreadable ({zip_path}): {e}")
        return {}


def _pinned_acf_identity(app_id, install_path) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """(per-depot GIDs, buildid) from the appmanifest near ``install_path``.

    ``install_path`` is ``<library>/steamapps/common/<game>``; the ACF is
    located by trying ``<ancestor>/steamapps/appmanifest_{app}.acf`` for
    each install ancestor (install-relative only — never other Steam
    libraries). An ACF with no usable InstalledDepots (missing,
    empty, or the broken FullyInstalled-but-empty shape) counts as
    absent entirely — ``(None, None)`` — never as an empty mismatch.
    """
    try:
        from utils.steam_acf import parse_acf_file
    except Exception as e:
        logger.debug(f"[VerifyFlow] ACF helpers unavailable for pinned identity: {e}")
        return None, None
    try:
        # Install-relative candidates only: ``find_appmanifest_path``
        # also scans every configured Steam library, which could bind
        # this install's identity to a different library's ACF.
        acf_path = None
        for anc in Path(install_path).parents:
            try:
                candidate = anc / "steamapps" / f"appmanifest_{app_id}.acf"
                if candidate.is_file():
                    acf_path = str(candidate)
                    break
            except Exception as e:
                logger.debug(f"[VerifyFlow] ACF candidate check failed at {anc}: {e}")
        if not acf_path:
            return None, None
        data = parse_acf_file(acf_path)
        state = data.get("AppState") if isinstance(data, dict) else None
        if not isinstance(state, dict):
            return None, None
        if str(state.get("appid")) != str(app_id):
            raise ValueError("ACF belongs to a different application")
        raw_depots = state.get("InstalledDepots")
        gids: Dict[str, str] = {}
        if isinstance(raw_depots, dict):
            for did, info in raw_depots.items():
                gid = info.get("manifest") if isinstance(info, dict) else None
                if gid is not None and str(did).isdigit() and str(gid).isdigit():
                    gids[str(did)] = str(gid)
        if not gids:
            logger.debug(
                f"[VerifyFlow] ACF {acf_path} has no usable InstalledDepots; "
                "treating as absent for pinned identity"
            )
            return None, None
        bid = str(state.get("buildid") or "").strip()
        return gids, (bid if bid and bid != "0" else None)
    except Exception as e:
        logger.debug(f"[VerifyFlow] Pinned ACF identity read failed for AppID {app_id}: {e}")
        raise


def _pinned_omega_gids(app_id, install_path) -> Optional[Dict[str, str]]:
    """A request identifies the app; committed depot state includes intact siblings."""
    from core.omega_resume import load_job_spec_file

    spec = load_job_spec_file(install_path)
    if spec is None:
        return None
    req = spec.get("request") or {}
    if spec.get("status") != "completed" or str(req.get("app_id")) != str(app_id):
        raise ValueError("Omega job is incomplete or belongs to a different app")
    requested = {}
    for item in req["depots"]:
        did, gid = str(item["depot_id"]), str(item["manifest_id"])
        if did in requested or not did.isdigit() or not gid.isdigit() or not int(did) or not int(gid):
            raise ValueError("invalid Omega depot identity")
        requested[did] = gid
    if not requested:
        raise ValueError("empty Omega job")
    raw = _read_depot_state(install_path, "depot.json")
    if raw is None:
        # A selective job alone does not attest to the entire installation.
        return None if req.get("filelist") else requested
    installed = {}
    for did, info in json.loads(raw)["depots"].items():
        if info.get("installing") is not None:
            raise ValueError("Omega has an unfinished depot update")
        installed[did] = str(info["manifest_id"])
    if not requested.items() <= installed.items():
        raise ValueError("Omega job conflicts with committed depot state")
    return installed


def _present_build_id(value) -> Optional[str]:
    bid = str(value or "").strip()
    return bid if bid and bid != "0" else None


def verify_pinned_install_identity(
    app_id,
    install_path,
    pinned_bid,
    snapshot_gids,
) -> Tuple[bool, str]:
    """Confirm the install at ``install_path`` is exactly ``pinned_bid``.

    Fail-closed: every present per-depot GID source (ACF InstalledDepots,
    Omega state, per-install manifest map) must equal ``snapshot_gids`` exactly, and every
    present build-level id (ACF buildid, metadata.json buildid, recorded
    installed build) must equal ``pinned_bid``. At least one per-depot
    source must exist. Returns ``(ok, reason)``; never raises.
    """
    bid = _present_build_id(pinned_bid)
    if bid is None:
        return False, (
            "Pinned build identity cannot be confirmed: no pinned build id "
            "is recorded for this game."
        )
    snap = {
        str(did): str(gid)
        for did, gid in (snapshot_gids or {}).items()
        if str(did).isdigit() and str(gid).isdigit()
    }
    if not snap:
        return False, (
            "Pinned build identity cannot be confirmed: the pinned snapshot "
            "bundle contains no depot manifests."
        )
    if not install_path or not Path(install_path).is_dir():
        return False, (
            "Pinned build identity cannot be confirmed: the installed game "
            "directory was not found."
        )

    try:
        acf_gids, acf_bid = _pinned_acf_identity(app_id, install_path)
    except Exception as e:
        logger.debug(f"[VerifyFlow] Pinned ACF identity failed for AppID {app_id}: {e}")
        return False, "Pinned build identity cannot be confirmed: invalid Steam appmanifest."
    try:
        omega_gids = _pinned_omega_gids(app_id, install_path)
    except Exception as e:
        logger.debug(f"[VerifyFlow] Pinned omega identity failed for AppID {app_id}: {e}")
        return False, "Pinned build identity cannot be confirmed: incomplete or conflicting Omega installation state."

    try:
        from core.tasks.depot_reconcile import recorded_gids

        meta = json.loads(_read_depot_state(install_path, "metadata.json") or b"{}")
        if meta.get("appid") and str(meta["appid"]) != str(app_id):
            return False, "Pinned build mismatch: installed metadata belongs to another app."
        recorded = recorded_gids(meta)
        if "installed_manifests" in meta and (not recorded or not meta.get("appid")):
            return False, "Pinned build identity cannot be confirmed: invalid installed manifest map."
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.debug("[VerifyFlow] Invalid pinned metadata for %s: %s", app_id, exc)
        return False, "Pinned build identity cannot be confirmed: unreadable installation metadata."
    # DDM's record survives a switch to Omega and can then be stale.
    ddm_gids = {}
    if not recorded and not omega_gids:
        try:
            if _read_depot_state(install_path, "depot.json") is None:
                ddm_gids = _legacy_ddm_gids(install_path, meta)
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("[VerifyFlow] Invalid DDM record: %s", exc)
            return False, "Pinned build identity cannot be confirmed: invalid DDM installation record."
    per_depot_sources = [
        ("the DDM installation record", ddm_gids),
        ("the installation metadata", recorded),
        ("the Steam appmanifest (ACF)", acf_gids),
        ("the omega install record", omega_gids),
    ]
    present = [(label, gids) for label, gids in per_depot_sources if gids]
    if not present:
        return False, (
            "Pinned build identity cannot be confirmed: no per-depot manifest "
            "record (installation metadata, DDM, Steam appmanifest or Omega record) was found for "
            "the installed game."
        )
    for label, gids in present:
        if gids == snap:
            continue
        for did in sorted(set(snap) | set(gids)):
            if did not in gids:
                return False, (
                    f"Pinned build mismatch: {label} has no manifest for depot "
                    f"{did}, but the pinned snapshot requires manifest {snap[did]}."
                )
            if did not in snap:
                return False, (
                    f"Pinned build mismatch: {label} records depot {did} "
                    f"(manifest {gids[did]}), which is not in the pinned snapshot."
                )
            if gids[did] != snap[did]:
                return False, (
                    f"Pinned build mismatch: {label} records depot {did} at "
                    f"manifest {gids[did]}, but the pinned snapshot requires "
                    f"manifest {snap[did]}. The installed build has drifted "
                    "from the pin (for example by a Steam update)."
                )
        return False, f"Pinned build mismatch: {label} does not match the pinned snapshot."

    build_ids = [
        ("the Steam appmanifest buildid", acf_bid),
        ("the installed metadata buildid", _present_build_id(meta.get("buildid"))),
    ]
    try:
        from utils.build_identity import read_installed_build

        build_ids.append(
            ("the recorded installed build", _present_build_id(read_installed_build(str(app_id))))
        )
    except Exception as e:
        logger.debug(f"[VerifyFlow] Pinned recorded-build read failed for AppID {app_id}: {e}")
    for label, value in build_ids:
        if value is not None and value != bid:
            return False, (
                f"Pinned build mismatch: {label} is {value}, but the pinned "
                f"build is {bid}. The installed build has drifted from the pin."
            )
    return True, ""


def resolve_pinned_verify_outcome(
    app_id,
    pinned_bid,
    snapshot_zip,
    install_path,
) -> VerifyOutcome:
    """Offline pinned-verify resolution against the pinned snapshot bundle.

    Never consults live Steam data. Any identity failure is an ``ERROR``
    outcome carrying the human-readable reason (the session fails closed
    on it); success yields ``PINNED`` with snapshot GIDs as both the live
    and target maps.
    """
    if not snapshot_zip or not Path(snapshot_zip).is_file():
        return VerifyOutcome(
            ERROR,
            error=(
                "The pinned snapshot bundle was not found, so the pinned "
                f"build cannot be verified: {snapshot_zip}"
            ),
        )
    snap = read_snapshot_zip_gids(snapshot_zip)
    if not snap:
        return VerifyOutcome(
            ERROR,
            error="The pinned snapshot bundle contains no depot manifests, so the pinned build cannot be verified.",
        )
    ok, reason = verify_pinned_install_identity(app_id, install_path, pinned_bid, snap)
    if not ok:
        return VerifyOutcome(ERROR, error=reason)
    return VerifyOutcome(
        PINNED,
        local_zip=str(snapshot_zip),
        live_gids=dict(snap),
        target_gids=dict(snap),
        source_label=f"pinned build {_present_build_id(pinned_bid) or pinned_bid}",
    )


class VerifySession:
    """One Verify request, from its local bundle to job submission.

    The Library dialog used to keep the resolution result, the active prompt
    and the next tier in eight separate methods. Those transitions live here
    now. The session advertises one terminal action at a time through
    ``VerifySessionHost`` and owns every choice in between.

    ``host.run_async`` must run ``work`` off the GUI thread and deliver
    ``done`` on the GUI thread, so all state mutations stay on the GUI thread.
    ``resolver`` is injectable for hermetic tests. Every terminal path requires
    a non-empty installed-depot target map; a resolver that omits it is treated
    as a failed verify rather than silently verifying an unscoped bundle.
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
        resolver: Optional[Callable[[str, str, str, Optional[str]], VerifyOutcome]] = None,
        auditor: Optional[Callable[..., Optional[VerifyAuditResult]]] = None,
    ) -> None:
        self._app_id = str(app_id)
        self._branch = branch or "public"
        self._name = name
        self._game_data = game_data
        self._local_zip = str(fpath)
        self._host = host
        self._resolver = resolver or resolve_verify_outcome
        self._live_session = resolver is None
        self._local_only = resolver is None and bool(game_data.get("_verify_local_only"))
        self._update = False
        self._route_live = resolver is None and bool(game_data.get("_require_proxy"))
        self._auditor = auditor
        self._audit_fail_closed = False
        self._audit_cancel_event: Optional[threading.Event] = None
        self._outcome: Optional[VerifyOutcome] = None
        self._finished = False

    def start(self) -> None:
        """Start the continuation, either by resolving or by fetching full."""
        if self._finished:
            return
        try:
            # Even without a cached zip, installed .DepotDownloader manifests
            # can be turned into a manifest-only bundle; resolution decides.
            self._resolve_async()
        except Exception as e:
            logger.error(
                f"[VerifyFlow] Could not start Verify for AppID {self._app_id}: {e}",
                exc_info=True,
            )
            self._cancel()

    def cancel(self) -> None:
        """Abort this session from outside (sets the audit cancel event)."""
        self._cancel()

    def _download_full(self) -> None:
        if self._finished:
            return
        self._host.download_full(self._game_data)
        self._finished = True

    def _submit_local(self, local_zip: Optional[str] = None) -> None:
        if self._finished:
            return
        local_zip = local_zip or self._local_zip
        logger.info(f"[VerifyFlow] Verifying against local bundle: {local_zip}")
        self._host.submit_local(local_zip, self._game_data)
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
            install_path = self._game_data.get("install_path")
            if self._local_only:
                outcome = _installed_outcome(self._app_id, install_path, self._local_zip)
                if self._outcome and self._outcome.kind == VERSION_CHOICE and outcome.kind == INSTALLED:
                    if outcome.target_gids != self._outcome.target_gids:
                        return VerifyOutcome(ERROR, error="Installed version changed. Start Verify again.")
                return outcome
            if self._route_live:
                from core.tasks.smart_update_task import acquire_preparation_proxy, release_preparation_proxy

                proxy, manager, _ = acquire_preparation_proxy(True)
                try:
                    if self._finished or not proxy:
                        return VerifyOutcome(ERROR, error="Verify route unavailable or cancelled.")
                    return self._resolver(
                        self._app_id, self._branch, self._local_zip, install_path,
                        proxy_url=proxy, require_proxy=True, check_version=not self._update,
                    )
                finally:
                    release_preparation_proxy(manager)
            if self._live_session:
                return self._resolver(self._app_id, self._branch, self._local_zip, install_path,
                                      check_version=not self._update)
            try:
                params = inspect.signature(self._resolver).parameters
                accepts_install_path = len(params) >= 4 or any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()
                )
            except (TypeError, ValueError):
                accepts_install_path = False
            if accepts_install_path:
                return self._resolver(
                    self._app_id, self._branch, self._local_zip, install_path
                )
            return self._resolver(self._app_id, self._branch, self._local_zip)
        except Exception as e:
            if self._route_live:
                return VerifyOutcome(ERROR, error="Proxied verification failed; no direct retry was attempted.")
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

    def _require_targets(self, outcome: VerifyOutcome) -> Optional[Dict[str, str]]:
        """Return the installed-depot target map, or cancel if it is absent.

        An empty map would make the UI skip its target checks and fall back to
        whatever the bundle happens to contain. That is exactly the stale-bundle
        outcome Verify is meant to prevent, so treat it as a failed resolution.
        """
        targets = {str(did): str(gid) for did, gid in (outcome.target_gids or {}).items()}
        if targets:
            return targets
        logger.error("[VerifyFlow] Resolver returned no installed-depot targets for AppID %s", self._app_id)
        try:
            self._host.warn(
                "Verify Failed",
                f"Could not resolve the installed depot targets for '{self._name}'; "
                "verification cannot continue.",
            )
        except Exception as e:
            logger.debug(f"[VerifyFlow] Could not show the missing-target warning: {e}")
        self._cancel()
        return None

    def _advance(self, outcome: VerifyOutcome) -> None:
        kind = outcome.kind
        if kind == VERSION_CHOICE:
            choice = self._host.ask(VerifyPrompt(
                kind=VERSION_CHOICE, title="Update Available",
                message=f"The installed manifests for {self._name} differ from branch {self._branch}. "
                        "Verify the installed version without updating, or install and verify the entire update. "
                        "Version differences are not evidence of corruption.",
                choices=(("Verify Installed Version", "installed"), ("Update & Verify", "update"), ("Cancel", "cancel")),
                default="installed", severity="question",
            ))
            if choice == "installed":
                self._local_only = True
                self._game_data["is_bundle_stale"] = True
            elif choice == "update":
                self._update = True
                self._game_data["_update_and_verify"] = True
                self._game_data.pop("selected_files_list", None)
                self._game_data.pop("selected_files_by_depot", None)
            else:
                self._cancel()
                return
            self._resolve_async()
        elif kind == INSTALLED:
            self._game_data["_verify_installed"] = True
            if self._game_data.get("update_status") == "update_available":
                self._game_data["is_bundle_stale"] = True
            self._game_data["_verify_target_gids"] = dict(outcome.target_gids)
            self._game_data["buildid"] = outcome.installed_build or self._game_data.get("buildid", "")
            self._submit_or_audit(outcome)
        elif kind == OFFLINE:
            self._ask_offline()
        elif kind == LOCAL:
            targets = self._require_targets(outcome)
            if targets is None:
                return
            self._game_data["_verify_target_gids"] = targets
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            self._game_data["_manifest_source_label"] = outcome.source_label or "the local bundle"
            self._submit_or_audit(outcome)
        elif kind == REFRESHED:
            if not outcome.failed:
                targets = self._require_targets(outcome)
                if targets is None:
                    return
                self._game_data["_verify_target_gids"] = targets
                self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
                self._game_data["_manifest_source_label"] = outcome.source_label or _generator_source_label()
                self._submit_or_audit(outcome)
            else:
                self._ask_refresh_failed()
        elif kind == PINNED:
            # Pinned verify never falls through to live manifests: both
            # the resolver outcome and the audit must be present and
            # successful, otherwise fail closed below.
            targets = {
                str(did): str(gid) for did, gid in (outcome.target_gids or {}).items()
            }
            if not targets:
                self._fail_closed_pinned(
                    "The pinned snapshot produced no depot targets, so the "
                    "pinned build cannot be verified safely."
                )
                return
            self._game_data["_verify_target_gids"] = targets
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            self._game_data["_manifest_source_label"] = outcome.source_label or "the pinned snapshot"
            self._game_data["_pin_build"] = True
            self._game_data["_is_rollback"] = True
            if self._auditor is None:
                self._fail_closed_pinned(
                    "The read-only audit is unavailable, so the pinned build "
                    "cannot be confirmed before verification. Refusing to "
                    "verify the pinned build against live manifests."
                )
                return
            self._submit_or_audit(outcome, fail_closed_on_audit_unavailable=True)
        elif kind == KEY_BUNDLE:
            self._ask_key_bundle()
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
        if choice == "installed" and self._live_session and not self._update:
            self._local_only = True
            self._resolve_async()
        elif choice == "retry":
            logger.info(f"[VerifyFlow] Retrying live lookup for AppID {self._app_id}")
            self._resolve_async()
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
        details = "; ".join(f"{did}: {err}" for did, err in failed)
        provider_label = outcome.source_label or "the configured manifest provider"
        self._host.warn(
            "Latest Manifests Unreachable",
            "ASSella could not fetch the latest manifests for "
            f"{len(failed_ids)} depot(s) ({', '.join(failed_ids)}) "
            f"from {provider_label}.\n\n"
            f"Provider errors: {details}\n\n"
            "Latest verification cannot continue until all required manifests are available.",
        )
        logger.info(
            f"[VerifyFlow] Verify cancelled for AppID {self._app_id} after refresh failure"
        )
        self._cancel()

    def _ask_key_bundle(self) -> None:
        outcome = self._outcome
        if outcome is None:
            self._cancel()
            return
        targets = self._require_targets(outcome)
        if targets is None:
            return
        choice = self._host.ask(self._key_bundle_prompt(outcome))
        if choice == "fetch":
            logger.info(f"[VerifyFlow] User approved key-bundle fetch for AppID {self._app_id}")
            # Stash live GIDs: stage 2 then checks the fetched bundle against
            # live Steam before it is used for verification.
            self._game_data["_verify_target_gids"] = targets
            self._game_data["_verify_live_gids"] = dict(outcome.live_gids or {})
            try:
                from core.manifest_provider import get_active_provider_label
                self._game_data["_manifest_source_label"] = get_active_provider_label(full=True)
            except Exception as e:
                logger.debug(f"[VerifyFlow] Could not label the key-bundle source: {e}")
            self._download_full()
        else:
            logger.info(
                f"[VerifyFlow] User cancelled verify for AppID {self._app_id} at key-bundle choice"
            )
            self._cancel()

    def _fail_closed_pinned(self, detail: str) -> None:
        """Refuse a pinned verify: warn explicitly and finish without submitting."""
        logger.warning(
            f"[VerifyFlow] Pinned verify refused for AppID {self._app_id}: {detail}"
        )
        try:
            self._host.warn("Pinned Verify Unavailable", detail)
        except Exception as e:
            logger.debug(f"[VerifyFlow] Could not show pinned-verify refusal: {e}")
        self._cancel()

    def _submit_or_audit(
        self, outcome: VerifyOutcome, *, fail_closed_on_audit_unavailable: bool = False
    ) -> None:
        """Submit directly, or run the opt-in read-only audit first.

        With no auditor configured (the default) behavior is exactly the
        pre-audit submit. Otherwise the auditor runs off the GUI thread
        via the same ``host.run_async`` marshaling the resolver uses; a
        ``None``/unexpected audit result falls through to submit — unless
        ``fail_closed_on_audit_unavailable`` (pinned verify), where an
        unavailable audit refuses the verify instead of submitting.
        """
        if self._update:
            # New-build differences are expected. Never offer a subset of an update.
            self._submit_local(outcome.local_zip)
            return
        self._audit_fail_closed = fail_closed_on_audit_unavailable
        if self._auditor is None:
            if fail_closed_on_audit_unavailable:
                self._fail_closed_pinned(
                    "The read-only audit is unavailable, so the pinned build "
                    "cannot be confirmed before verification. Refusing to "
                    "verify the pinned build against live manifests."
                )
                return
            self._submit_local(outcome.local_zip)
            return
        install_path = self._game_data.get("install_path")
        targets = {
            str(did): str(gid) for did, gid in (outcome.target_gids or {}).items()
        }
        event = threading.Event()
        self._audit_cancel_event = event
        auditor = self._auditor

        def work():
            return auditor(
                self._app_id,
                install_path,
                outcome.local_zip,
                targets,
                cancel_event=event,
            )

        try:
            self._host.run_async(work, self._on_audit_result)
        except Exception as e:
            logger.error(
                f"[VerifyFlow] Could not dispatch verify audit for AppID {self._app_id}: {e}",
                exc_info=True,
            )
            if fail_closed_on_audit_unavailable:
                self._fail_closed_pinned(
                    "The read-only audit could not run, so the pinned build "
                    "cannot be confirmed before verification. Refusing to "
                    "verify the pinned build against live manifests."
                )
            else:
                self._cancel()

    def _on_audit_result(self, result) -> None:
        if self._finished:
            return
        try:
            if not isinstance(result, VerifyAuditResult):
                if self._local_only:
                    self._host.warn("Verify Unavailable", "Could not verify the installed manifests. No update was started.")
                    self._cancel()
                    return
                if self._audit_fail_closed:
                    logger.warning(
                        f"[VerifyFlow] Pinned verify audit unavailable for AppID {self._app_id} "
                        f"(unexpected result type {type(result).__name__}); refusing to submit."
                    )
                    self._fail_closed_pinned(
                        "The read-only audit is unavailable, so the pinned build "
                        "cannot be confirmed before verification. Refusing to "
                        "verify the pinned build against live manifests."
                    )
                    return
                logger.warning(
                    f"[VerifyFlow] Verify audit unavailable for AppID {self._app_id} "
                    f"(unexpected result type {type(result).__name__}); "
                    "submitting without pre-check."
                )
                outcome = self._outcome
                self._submit_local(outcome.local_zip if outcome else self._local_zip)
                return
            self._ask_audit(result)
        except Exception as e:
            # The dialog may have closed while auditing; never strand the fetch.
            logger.debug(f"[VerifyFlow] Verify audit continuation failed: {e}")
            if self._audit_fail_closed and not self._finished:
                self._fail_closed_pinned(
                    "The read-only audit could not complete, so the pinned build "
                    "cannot be confirmed before verification. Refusing to "
                    "verify the pinned build against live manifests."
                )
            else:
                self._cancel()

    @staticmethod
    def _audit_findings_items(audit: VerifyAuditResult):
        """Checklist rows (path, size, category, depot) grouped missing → modified → symlink."""
        def _depot_for(path, *maps):
            for m in maps:
                for did, paths in (m or {}).items():
                    if path in paths:
                        return str(did)
            return ""

        sizes = audit.file_sizes or {}
        items = []
        seen = set()
        for p in audit.missing:
            if p in seen:
                continue
            seen.add(p)
            items.append((p, _audit_int(sizes.get(p, 0)), "missing",
                          _depot_for(p, audit.missing_by_depot)))
        for p in _dedup_preserve_order((*audit.size_mismatch, *audit.corrupt)):
            if p in seen:
                continue
            seen.add(p)
            items.append((p, _audit_int(sizes.get(p, 0)), "modified",
                          _depot_for(p, audit.size_mismatch_by_depot, audit.corrupt_by_depot)))
        for p in audit.symlink_mismatch:
            if p in seen:
                continue
            seen.add(p)
            items.append((p, _audit_int(sizes.get(p, 0)), "symlink",
                          _depot_for(p, audit.symlink_mismatch_by_depot)))
        return tuple(items)

    def _ask_audit(self, audit: VerifyAuditResult) -> None:
        outcome = self._outcome
        local_zip = outcome.local_zip if outcome else self._local_zip
        if audit.intact:
            prompt = VerifyPrompt(
                kind="audit_intact",
                title="Files Intact",
                message=(
                    f"All {audit.ok_files} of {audit.total_files} file(s) match the "
                    f"installed manifests ({audit.verified_bytes:,} bytes verified)."
                    + ("\n\nAn update is still available." if self._local_only and self._game_data.get("is_bundle_stale") else "")
                ),
                choices=(("Done", "done"), ("Force Full Verify", "full")),
                default="done",
                severity="information",
            )
            choice = self._host.ask(prompt)
            if choice == "full":
                logger.info(
                    f"[VerifyFlow] User forced full verify after intact audit for AppID {self._app_id}"
                )
                self._game_data.pop("selected_files_list", None)
                self._game_data.pop("selected_files_by_depot", None)
                self._submit_local(local_zip)
            else:
                logger.info(
                    f"[VerifyFlow] User accepted intact audit for AppID {self._app_id}; verify done"
                )
                self._game_data.pop("selected_files_list", None)
                self._game_data.pop("selected_files_by_depot", None)
                self._cancel()
            return

        affected = audit.all_affected
        modified = audit.modified_or_corrupt
        preview = ", ".join(affected[:5])
        if len(affected) > 5:
            preview += f" … and {len(affected) - 5} more"
        message = (
            f"Verify found problems: {len(audit.missing)} missing, "
            f"{len(modified)} modified/corrupt ({len(affected)} affected total).\n\n"
            f"Affected: {preview}\n\n"
            "Repair only the affected files, or run a full verify?"
        )
        if audit.missing and modified:
            choices = (
                (f"Repair Missing Only ({len(audit.missing)})", "repair_missing"),
                (f"Repair All Affected ({len(affected)})", "repair_all"),
                ("Cancel", "cancel"),
            )
        else:
            choices = (
                (f"Repair Affected ({len(affected)})", "repair_all"),
                ("Full Verify", "full"),
                ("Cancel", "cancel"),
            )
        # Checklist-capable hosts get per-file items; everyone else keeps
        # the legacy choice prompt below byte-identical.
        ask_findings = getattr(self._host, "ask_findings", None)
        if callable(ask_findings):
            items = self._audit_findings_items(audit)
            if items:
                findings_prompt = VerifyPrompt(
                    kind="audit_findings",
                    title="Verify Found Problems",
                    message=message,
                    choices=choices,
                    default=choices[0][1],
                    severity="question",
                    items=items,
                )
                try:
                    raw = ask_findings(findings_prompt)
                except Exception as e:
                    logger.debug(f"[VerifyFlow] Findings prompt failed: {e}")
                    if self._audit_fail_closed:
                        self._fail_closed_pinned(
                            "The verify findings prompt could not be shown, so the "
                            "pinned build cannot be confirmed before verification. "
                            "Refusing to verify the pinned build against live manifests."
                        )
                    else:
                        self._cancel()
                    return
                if isinstance(raw, tuple) and len(raw) == 2:
                    fchoice, fchecked = raw
                    checked_set = {str(p) for p in (fchecked or ())}
                elif raw == "repair_all":
                    fchoice, checked_set = "repair", {p for p, _s, _c, _d in items}
                elif raw == "full":
                    fchoice, checked_set = "full", set()
                else:
                    fchoice, checked_set = "cancel", set()
                if fchoice == "repair_all":
                    fchoice = "repair"
                if fchoice == "repair":
                    ordered = [p for p in affected if p in checked_set]
                    if not ordered:
                        self._game_data.pop("selected_files_list", None)
                        self._game_data.pop("selected_files_by_depot", None)
                        self._cancel()
                        return
                    logger.info(
                        f"[VerifyFlow] Repairing {len(ordered)} checked file(s) for AppID {self._app_id}"
                    )
                    self._game_data["selected_files_list"] = ordered
                    affected_by_depot = audit.affected_files_by_depot()
                    if affected_by_depot:
                        self._game_data["selected_files_by_depot"] = {
                            did: [p for p in paths if p in checked_set]
                            for did, paths in affected_by_depot.items()
                        }
                    self._submit_local(local_zip)
                    return
                if fchoice == "full":
                    logger.info(
                        f"[VerifyFlow] User chose full verify after audit findings for AppID {self._app_id}"
                    )
                    self._game_data.pop("selected_files_list", None)
                    self._game_data.pop("selected_files_by_depot", None)
                    self._submit_local(local_zip)
                    return
                logger.info(
                    f"[VerifyFlow] User cancelled verify after audit findings for AppID {self._app_id}"
                )
                self._game_data.pop("selected_files_list", None)
                self._game_data.pop("selected_files_by_depot", None)
                self._cancel()
                return
        prompt = VerifyPrompt(
            kind="audit_findings",
            title="Verify Found Problems",
            message=message,
            choices=choices,
            default=choices[0][1],
            severity="question",
        )
        choice = self._host.ask(prompt)
        if choice == "repair_missing":
            logger.info(
                f"[VerifyFlow] Repairing {len(audit.missing)} missing file(s) for AppID {self._app_id}"
            )
            self._game_data["selected_files_list"] = list(audit.missing)
            if audit.missing_by_depot:
                self._game_data["selected_files_by_depot"] = {
                    did: list(paths)
                    for did, paths in audit.missing_by_depot.items()
                }
            self._submit_local(local_zip)
        elif choice == "repair_all":
            logger.info(
                f"[VerifyFlow] Repairing {len(affected)} affected file(s) for AppID {self._app_id}"
            )
            self._game_data["selected_files_list"] = list(affected)
            affected_by_depot = audit.affected_files_by_depot()
            if affected_by_depot:
                self._game_data["selected_files_by_depot"] = {
                    did: list(paths) for did, paths in affected_by_depot.items()
                }
            self._submit_local(local_zip)
        elif choice == "full":
            logger.info(
                f"[VerifyFlow] User chose full verify after audit findings for AppID {self._app_id}"
            )
            self._game_data.pop("selected_files_list", None)
            self._game_data.pop("selected_files_by_depot", None)
            self._submit_local(local_zip)
        else:
            logger.info(
                f"[VerifyFlow] User cancelled verify after audit findings for AppID {self._app_id}"
            )
            self._game_data.pop("selected_files_list", None)
            self._game_data.pop("selected_files_by_depot", None)
            self._cancel()

    def _cancel(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self._audit_cancel_event is not None:
            self._audit_cancel_event.set()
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
                "Checking the latest version requires a connection."
            ),
            choices=((("Verify Installed Version", "installed"),) if self._live_session and not self._update else ())
                    + (("Retry", "retry"), ("Cancel", "cancel")),
            default="retry",
            severity="warning",
        )

    def _key_bundle_prompt(self, outcome: VerifyOutcome) -> VerifyPrompt:
        new_desc = ", ".join(
            f"{name or depot_id} [{depot_id}]"
            for depot_id, _, name in outcome.hubcap_needed
        )
        try:
            from core.manifest_provider import get_active_provider_label
            provider_label = get_active_provider_label(full=True)
        except Exception:
            provider_label = "the selected manifest provider"
        return VerifyPrompt(
            kind=KEY_BUNDLE,
            title="New Depots Need Keys",
            message=(
                f"'{self._name}' has {len(outcome.hubcap_needed)} required depot(s) "
                f"without cached keys: {new_desc}.\n\n"
                f"Their encryption keys are not cached. ASSella can fetch them from "
                f"{provider_label}; that may use the provider's daily quota.\n\n"
                "How do you want to verify?"
            ),
            choices=(
                ("Fetch Keys && Verify", "fetch"),
                ("Cancel", "cancel"),
            ),
            default="fetch",
            severity="question",
        )
