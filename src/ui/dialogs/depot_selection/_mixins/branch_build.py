"""Branch and build selection from the header, plus the build pin and
manifest-override accessors."""

import logging
import re

from pathlib import Path
from typing import Optional, Dict

from PyQt6.QtWidgets import QPushButton

from ui.dialogs.themed_message_box import ThemedMessageBox
from utils.settings import get_settings

logger = logging.getLogger(__name__)


def _usable_uint64(value) -> bool:
    # Delegates to the one shared positive-uint64 validator (canonical
    # str or None; bools/overflow/malformed refused there).
    from utils.download_selection import positive_uint64_id

    return positive_uint64_id(value) is not None


def _explicit_manifest_entry_gid(d_info, branch):
    """Raw GID from the row's own ``manifests[branch]`` entry (or None).

    Unlike ``resolve_branch_manifest_gid``, this never falls back to the
    row's mutable ``manifest_id`` — essential for public when that field
    may already have been overwritten by a beta branch switch.
    """
    if not isinstance(d_info, dict):
        return None
    manifests = d_info.get("manifests")
    if not isinstance(manifests, dict):
        return None
    entry = manifests.get(branch)
    if isinstance(entry, dict):
        return entry.get("gid")
    return entry


def _capture_public_baseline(depots_source, app_id):
    """Original public GIDs captured at dialog construction, per depot.

    Branch switching mutates row ``manifest_id`` in place; without this
    snapshot a beta-mutated ID would masquerade as a public target on the
    way back. Captured from the row's public manifest entry first, else
    its original bundle ``manifest_id`` (public by construction).
    """
    from utils.branch_helpers import resolve_branch_manifest_gid
    from utils.download_selection import positive_uint64_id

    targets: Dict[str, str] = {}
    source = depots_source or {}
    for did, d_info in source.items():
        if str(did) == str(app_id) and len(source) > 1:
            continue
        if not isinstance(d_info, dict):
            continue
        gid = resolve_branch_manifest_gid(d_info, "public")
        if _usable_uint64(gid):
            targets[str(did)] = positive_uint64_id(gid)
        elif _usable_uint64(d_info.get("manifest_id")):
            targets[str(did)] = positive_uint64_id(d_info.get("manifest_id"))
    return targets


def _validated_branch_targets(depots_source, branch, app_id, checked_ids=None, *, baseline_public=None):
    """Split checked depots into (validated ``{id: gid_str}``, invalid ids).

    Every checked depot must carry a usable GID for ``branch`` itself
    (via the shared ``resolve_branch_manifest_gid`` — no public fallback
    for non-public branches — validated as a positive uint64), or for
    ``public`` only an existing usable bundle ``manifest_id``. The app's
    own container depot is excluded per the existing loop rules.
    ``checked_ids=None`` considers every depot in the source.
    """
    from utils.branch_helpers import resolve_branch_manifest_gid
    from utils.download_selection import positive_uint64_id

    source = depots_source or {}
    if checked_ids is None:
        wanted = [str(d) for d in source.keys()]
    else:
        wanted = [str(d) for d in checked_ids]
    targets: Dict[str, str] = {}
    invalid: list = []
    for did in wanted:
        if str(did) == str(app_id) and len(source) > 1:
            continue
        d_info = source.get(did)
        if d_info is None and did.isdigit():
            d_info = source.get(int(did))
        if not isinstance(d_info, dict):
            invalid.append(did)
            continue
        if branch == "public" and baseline_public is not None:
            # Baseline-tracked dialogs: explicit public manifest entry or
            # the captured original public GID only — never the resolver's
            # manifest_id fallback (that field may hold a beta GID by now).
            _row_gid = _explicit_manifest_entry_gid(d_info, "public")
            if _usable_uint64(_row_gid):
                targets[did] = positive_uint64_id(_row_gid)
            elif _usable_uint64(baseline_public.get(did)):
                targets[did] = positive_uint64_id(baseline_public.get(did))
            else:
                invalid.append(did)
            continue
        gid = resolve_branch_manifest_gid(d_info, branch)
        if _usable_uint64(gid):
            targets[did] = positive_uint64_id(gid)
        elif branch == "public" and _usable_uint64(d_info.get("manifest_id")):
            targets[did] = positive_uint64_id(d_info.get("manifest_id"))
        else:
            invalid.append(did)
    return targets, invalid


def _validated_final_targets(
    depots_source, branch, app_id, checked_ids, *,
    job_targets=None, job_branch=None, existing_overrides=None, recovered=None,
    baseline_public=None, job_build_id=None, accepted_build_id=None,
    authoritative=False,
):
    """Resolve the EXACT final selected target map, or list invalid checked ids.

    One authoritative seam for required-route accepts. Per checked depot,
    precedence (first usable positive-uint64 source wins; a present but
    malformed explicit override is invalid, never silently substituted):

    1. explicit validated overrides already on the dialog (accurate
       historical/recommended pins and branch-change targets — never
       clobbered by the latest-branch job map);
    2. the job-scoped manifest map, identity-qualified: usable only when
       BOTH its branch and its build ID match the accepted branch/build
       (SmartUpdate/parsed top-level GIDs — depot rows themselves may
       carry only keys/display data);
    3. recovered-manifest GIDs confirmed by the contents check;
    4. current-branch row data (``resolve_branch_manifest_gid``, plus
       public ``manifest_id`` fallback for ``public`` only).

    With ``authoritative=True`` (a canonical manifest_targets snapshot
    was supplied), sources 2–4 collapse to the identity-qualified job
    map only: an absent target REFUSES instead of falling through to
    old-build job targets or mutable row ``manifest_id`` values (which
    may carry a previous build's GIDs). Explicit overrides (source 1,
    already identity-stamped by the branch/historical paths that set
    them) remain authoritative. Legacy/manual callers without a
    snapshot keep the 2–4 fallthrough chain.

    Returns ``(targets, invalid_ids)``; targets contains exactly the
    checked depots that resolved, in checked order.
    """
    from utils.branch_helpers import resolve_branch_manifest_gid
    from utils.download_selection import positive_uint64_id

    source = depots_source or {}
    overrides = existing_overrides or {}
    recovered_map = recovered or {}
    targets: Dict[str, str] = {}
    invalid: list = []
    for raw_did in checked_ids or []:
        did = str(raw_did)
        if did == str(app_id) and len(source) > 1:
            continue
        d_info = source.get(did)
        if d_info is None and did.isdigit():
            d_info = source.get(int(did))
        if not isinstance(d_info, dict):
            d_info = {}
        resolved = None
        if did in overrides:
            if _usable_uint64(overrides[did]):
                resolved = overrides[did]
            else:
                invalid.append(did)
                continue
        elif authoritative:
            _job_gid = (job_targets or {}).get(did)
            _job_canonical = positive_uint64_id(_job_gid) if _usable_uint64(_job_gid) else None
            _accepted_canonical = positive_uint64_id(accepted_build_id)
            _job_build_canonical = positive_uint64_id(job_build_id)
            if (
                job_targets
                and job_branch is not None
                and str(job_branch) == str(branch)
                and _job_canonical is not None
                and _accepted_canonical is not None
                and _job_build_canonical == _accepted_canonical
            ):
                resolved = _job_canonical
            else:
                invalid.append(did)
                continue
        elif (
            job_targets
            and job_branch is not None
            and str(job_branch) == str(branch)
            and _usable_uint64(job_targets.get(did))
        ):
            resolved = job_targets.get(did)
        elif _usable_uint64(recovered_map.get(did)):
            resolved = recovered_map.get(did)
        else:
            if branch == "public" and baseline_public is not None:
                _row_gid = _explicit_manifest_entry_gid(d_info, "public")
                if _usable_uint64(_row_gid):
                    resolved = _row_gid
                elif _usable_uint64(baseline_public.get(did)):
                    resolved = baseline_public.get(did)
            else:
                row_gid = resolve_branch_manifest_gid(d_info, branch)
                if _usable_uint64(row_gid):
                    resolved = row_gid
                elif branch == "public" and _usable_uint64(d_info.get("manifest_id")):
                    resolved = d_info.get("manifest_id")
        if resolved is None:
            invalid.append(did)
        else:
            targets[did] = positive_uint64_id(resolved) or str(resolved)
    return targets, invalid


def _normalize_manifest_targets(manifest_targets, default_branch=None):
    """Normalize the job-scoped carrier to ``{branch, targets}`` or None.

    Accepts the structured form ``{"branch": ..., "targets": {did: gid}}``
    (preferred — branch association is explicit) and the flat gid-dict
    form (branch = the dialog's initial branch). Values are kept raw;
    positive-uint64 validation happens at final-target resolution.
    """
    if not isinstance(manifest_targets, dict) or not manifest_targets:
        return None
    from utils.download_selection import positive_uint64_id

    if isinstance(manifest_targets.get("targets"), dict):
        # Whole canonical snapshot: preserve build/require/pin identity
        # (extra keys accepted; build_id canonicalized, unknown -> None).
        return {
            "branch": str(manifest_targets.get("branch") or default_branch or "public"),
            "build_id": positive_uint64_id(manifest_targets.get("build_id")),
            "targets": {str(k): v for k, v in manifest_targets["targets"].items()},
            "require_proxy": bool(
                manifest_targets.get("require_proxy")
                or manifest_targets.get("_require_proxy")
            ),
            "pinned": bool(
                manifest_targets.get("pinned")
                or manifest_targets.get("pin_build")
                or manifest_targets.get("_pin_build")
            ),
        }
    return {
        "branch": str(default_branch or "public"),
        "build_id": None,
        "targets": {str(k): v for k, v in manifest_targets.items()},
        "require_proxy": False,
        "pinned": False,
    }


class BranchBuildMixin:
    """Branch and build selection, plus the build pin and manifest overrides."""

    def get_selected_branch(self) -> str:
        if hasattr(self, "branch_combo") and self.branch_combo is not None:
            return self.branch_combo.currentText().strip()
        return getattr(self, "branch", "public") or "public"

    def _resolve_local_buildid(self) -> str:
        """Attempt to resolve installed build ID from local appmanifest or QSettings."""
        aid = str(getattr(self, "app_id", "") or "").strip()
        if not aid or aid in ("0", "N/A", "unknown"):
            return ""
        try:
            from utils.build_identity import resolve_installed_build
            from utils.settings import get_settings

            return resolve_installed_build(aid, prefer="acf", settings=get_settings()).build_id
        except Exception:
            return ""

    def _try_resolve_historical_buildid_async(self):
        """If bundle is stale and build ID is unknown, check SteamDB cache in background."""
        aid_str = str(getattr(self, "app_id", "") or "").strip()
        if not aid_str.isdigit() or aid_str in ("0", "N/A", "unknown"):
            return
        aid_int = int(aid_str)

        def _worker():
            try:
                from core.steamdb_scraper import SteamDBBuildsCache
                cached_builds = SteamDBBuildsCache().get_builds(aid_int) or []
                if not cached_builds:
                    return

                zip_manifests = {}
                depots_dict = getattr(self, "depots", {}) or {}
                from utils.depot_utils import iter_depot_manifest_gids
                sel_branch = getattr(self, "branch", "public")
                for did, ddata in depots_dict.items():
                    gids = iter_depot_manifest_gids(ddata, sel_branch)
                    if gids:
                        zip_manifests[str(did)] = gids

                if not zip_manifests:
                    return

                for cb in cached_builds:
                    c_depots = cb.get("depots", {})
                    if any(
                        str(d_id) in c_depots and str(c_depots[str(d_id)].get("manifest_id")) in m_ids
                        for d_id, m_ids in zip_manifests.items()
                    ):
                        matched_bid = str(cb.get("buildid", "")).strip()
                        if matched_bid:
                            def _update_ui(bid=matched_bid):
                                if not getattr(self, "_selected_build_id", None) or self._selected_build_id == getattr(self, "current_build_id", ""):
                                    self.current_build_id = bid
                                    self._selected_build_id = bid
                                    if hasattr(self, "builds_btn") and self.builds_btn is not None:
                                        self.builds_btn.setText(f"Build: {bid} (Older)")
                            from utils.main_thread import post_to_main_thread
                            post_to_main_thread(_update_ui)
                            break
            except Exception as e:
                logger.debug(f"[DepotSelection] Background build ID match failed: {e}")

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    def get_selected_build(self) -> Optional[str]:
        return getattr(self, "_selected_build_id", None) or self.current_build_id

    def get_accepted_selection(self):
        """COPY of the frozen accepted snapshot, or None if not published.

        Published only on successful required accept (just before the
        dialog accepts); consumers derive selected IDs from
        ``snapshot["targets"].keys()`` — one atomic contract.
        """
        snap = getattr(self, "_accepted_selection", None)
        if not isinstance(snap, dict):
            return None
        return {**snap, "targets": dict(snap.get("targets") or {})}

    def is_build_pinned(self) -> bool:
        return getattr(self, "_is_build_pinned", False)

    def get_manifest_overrides(self) -> Dict[str, str]:
        return getattr(self, "_manifest_overrides", {})

    def _on_branch_changed(self, new_branch: str):
        if not new_branch:
            return
        _validated_targets = None
        if getattr(self, "_require_proxy", False):
            # Validate the FULL available target map before any mutation
            # (matching the legacy loop's all-available semantics): every
            # currently checked depot must be covered by it, and the map
            # itself is what gets applied — so a valid depot checked later
            # is already targeted, while an invalid depot checked later is
            # still refused at accept. Unselected unsupported depots are
            # simply absent from the map (never block, never targeted).
            try:
                _checked_now = self.get_selected_depots()
            except Exception:
                _checked_now = list((getattr(self, "depots", {}) or {}).keys())
            _validated_targets, _all_invalid = _validated_branch_targets(
                getattr(self, "depots", {}) or {}, new_branch, self.app_id, None,
                baseline_public=getattr(self, "_baseline_public_targets", None),
            )
            _invalid_targets = [
                str(d) for d in _checked_now if str(d) not in _validated_targets
            ]
            _branch_info = (getattr(self, "branches", {}) or {}).get(new_branch)
            _known_bid = _branch_info.get("buildid") if isinstance(_branch_info, dict) else None
            _snap_now = getattr(self, "_manifest_targets", None) or {}
            if _snap_now.get("branch") == new_branch and _usable_uint64(_snap_now.get("build_id")):
                # Returning to the snapshot's initial branch: its build IDs
                # the job identity, outranking a stale branches-dict bid.
                _known_bid = _snap_now.get("build_id")
            _bid_known = _usable_uint64(_known_bid)
            if _invalid_targets or not _bid_known:
                # Refuse BEFORE any state change: the live PICS lookup below
                # would be an unrouted GUI-thread request. Restore the
                # visible combo selection; branch/build/pin/overrides and
                # depot selection all stay exactly as they were.
                if hasattr(self, "branch_combo") and self.branch_combo is not None:
                    _prev_branch = getattr(self, "branch", "public") or "public"
                    self.branch_combo.blockSignals(True)
                    try:
                        _idx = self.branch_combo.findText(_prev_branch)
                        if _idx >= 0:
                            self.branch_combo.setCurrentIndex(_idx)
                    finally:
                        self.branch_combo.blockSignals(False)
                if _invalid_targets:
                    _refusal_text = (
                        f"Depot(s) {', '.join(_invalid_targets)} have no usable "
                        f"manifest for branch '{new_branch}', and the live lookup "
                        "is unavailable under this job's required Stealth route. "
                        f"Staying on branch '{getattr(self, 'branch', 'public')}'."
                    )
                else:
                    _refusal_text = (
                        f"The build ID for branch '{new_branch}' is not known "
                        "locally, so it cannot be presented as that branch's "
                        "build under this job's required Stealth route. "
                        f"Staying on branch '{getattr(self, 'branch', 'public')}'."
                    )
                ThemedMessageBox.warning(self, "Branch Change Unavailable", _refusal_text)
                return
        self.branch = new_branch
        b_info = self.branches.get(new_branch)
        new_bid = ""
        if isinstance(b_info, dict) and b_info.get("buildid"):
            new_bid = str(b_info["buildid"]).strip()
        _snap_now = getattr(self, "_manifest_targets", None) or {}
        if _snap_now.get("branch") == new_branch and _usable_uint64(_snap_now.get("build_id")):
            new_bid = str(_snap_now.get("build_id"))
        if new_bid:
            self.current_build_id = new_bid
            self._selected_build_id = new_bid
            if hasattr(self, "builds_btn") and self.builds_btn is not None:
                self.builds_btn.setText(f"Build: {new_bid}")

        self._is_build_pinned = (new_branch != "public")
        if hasattr(self, "builds_btn") and self.builds_btn is not None:
            self._update_build_btn_style()

        # Update manifest overrides for the selected branch
        from utils.branch_helpers import resolve_branch_manifest_gid
        self._manifest_overrides.clear()

        depots_source = self.depots
        has_branch_manifests = any(
            isinstance(d, dict) and "manifests" in d for d in self.depots.values()
        )
        from utils.kuroko.categories import Category, is_category_masked

        if (
            not has_branch_manifests
            and self.app_id
            and not getattr(self, "_require_proxy", False)
            and not is_category_masked(
                Category.LIVE_API, settings=getattr(self, "_settings", None)
            )
        ):
            try:
                from core.steam_api import get_depot_info_from_api
                pics_info = get_depot_info_from_api(self.app_id)
                if pics_info and pics_info.get("depots"):
                    depots_source = pics_info["depots"]
                    for did, d_data in depots_source.items():
                        if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                            if "manifests" in d_data:
                                self.depots[str(did)]["manifests"] = d_data["manifests"]
            except Exception as e:
                logger.debug(f"[DepotSelection] Could not fetch PICS depot info for branch manifests: {e}")

        if _validated_targets is not None:
            # Required route: apply ONLY the pre-validated checked map —
            # no second unvalidated pass that could fall back to old GIDs.
            # Public switches commit the validated public map too (not
            # cleared), attaching the current public identity.
            for did, gid in _validated_targets.items():
                self._manifest_overrides[str(did)] = gid
                if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                    self.depots[str(did)]["manifest_id"] = gid
            logger.info(f"[DepotSelection] Branch '{new_branch}' (Build {new_bid}) manifest overrides: {self._manifest_overrides}")
        elif new_branch != "public":
            for did, d_info in depots_source.items():
                if str(did) == str(self.app_id):
                    continue
                gid = resolve_branch_manifest_gid(d_info, new_branch)
                if gid:
                    self._manifest_overrides[str(did)] = str(gid)
                    if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                        self.depots[str(did)]["manifest_id"] = str(gid)
            logger.info(f"[DepotSelection] Branch '{new_branch}' (Build {new_bid}) manifest overrides: {self._manifest_overrides}")
        else:
            for did, d_info in depots_source.items():
                if str(did) == str(self.app_id):
                    continue
                gid = resolve_branch_manifest_gid(d_info, "public")
                if gid:
                    if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                        self.depots[str(did)]["manifest_id"] = str(gid)
            logger.info(f"[DepotSelection] Switched to public branch (Build {new_bid})")

    def _update_build_btn_style(self):
        if getattr(self, "_is_build_pinned", False):
            self.builds_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(255, 255, 255, 0.08);
                    border: 1px solid {self.accent_color};
                    border-radius: 6px;
                    color: {self.accent_color};
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 12px;
                }}
                QPushButton:hover {{
                    background-color: rgba(255, 255, 255, 0.14);
                    border: 1px solid {self.accent_color};
                }}
            """)
        elif getattr(self, "is_bundle_stale", False):
            self.builds_btn.setStyleSheet("""
                QPushButton {
                    background-color: rgba(230, 126, 34, 0.12);
                    border: 1px solid rgba(230, 126, 34, 0.6);
                    border-radius: 6px;
                    color: #f39c12;
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 12px;
                }
                QPushButton:hover {
                    background-color: rgba(230, 126, 34, 0.22);
                    border-color: #f39c12;
                    color: #f39c12;
                }
            """)
        else:
            accent_r, accent_g, accent_b = self._resolve_accent_colors() if hasattr(self, "_resolve_accent_colors") else (192, 108, 132)
            self.builds_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba(255, 255, 255, 0.06);
                    border: 1px solid rgba({accent_r}, {accent_g}, {accent_b}, 0.35);
                    border-radius: 6px;
                    color: #FFFFFF;
                    font-size: 8.5pt;
                    font-weight: 600;
                    padding: 2px 12px;
                }}
                QPushButton:hover {{
                    background-color: rgba(255, 255, 255, 0.12);
                    border-color: {self.accent_color};
                    color: {self.accent_color};
                }}
            """)
        if hasattr(self, "builds_btn") and self.builds_btn is not None:
            self.builds_btn.adjustSize()

    def _apply_build_selection(self, selected_bid: str, patch_depots: dict):
        if not selected_bid:
            return
        self._selected_build_id = selected_bid
        self.builds_btn.setText(f"Build: {selected_bid}")
        has_mid_diff = bool(patch_depots)
        if self.current_build_id and selected_bid == self.current_build_id and not has_mid_diff:
            self._is_build_pinned = False
        else:
            self._is_build_pinned = True
        self._update_build_btn_style()

        if patch_depots:
            for did, info in patch_depots.items():
                mid = info.get("manifest_id") if isinstance(info, dict) else str(info)
                if mid:
                    self._manifest_overrides[str(did)] = str(mid)
                    if str(did) in self.depots and isinstance(self.depots[str(did)], dict):
                        self.depots[str(did)]["manifest_id"] = str(mid)
                    logger.info(f"[DepotSelection] Overrode depot {did} manifest to {mid} for build {selected_bid}")

    def _on_builds_clicked(self):
        from utils.kuroko.categories import Category, is_category_masked

        if is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        ):
            # Build browsing launches unrouted network lookups; a manual
            # click is not proxy consent. Refuse before constructing the
            # dialog, leaving branch/build/pin/selection untouched.
            ThemedMessageBox.warning(
                self,
                "Browse Builds Unavailable",
                "Browsing historical builds requires network lookups that "
                "cannot honor this job's required Stealth route. Staying on "
                "the current build.",
            )
            return
        first_depot = next(iter(self.depots.keys())) if self.depots else str(self.app_id)
        active_bid = getattr(self, "_selected_build_id", None) or self.current_build_id

        from ui.dialogs.build_selection_dialog import BuildSelectionDialog
        dlg = BuildSelectionDialog(
            parent=self,
            app_id=self.app_id,
            game_name=self.game_name,
            current_build_id=active_bid,
            accent_color=self.accent_color,
            depots_dict=self.depots,
            default_depot_id=first_depot,
        )
        if dlg.exec():
            selected_bid, patch_depots = dlg.get_selected_build()
            self._apply_build_selection(selected_bid, patch_depots)
