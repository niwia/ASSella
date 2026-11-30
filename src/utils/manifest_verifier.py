"""
Modular manifest checks for downloaded bundles.

Stage 2 compares the manifest IDs inside an extracted zip against the live
per-depot plan (or the scalar cache when no live plan is available).
"""

import logging
from typing import Dict, Optional, Tuple

from utils.settings import get_settings

logger = logging.getLogger(__name__)


def verify_extracted_zip_manifest(
    app_id: str,
    parsed_zip_data: dict,
    is_update: bool = False,
    expected_gids: Optional[Dict[str, str]] = None,
    require_expected: bool = False,
) -> Tuple[bool, str]:
    """
    Stage 2 Verification:
    Compares the manifest IDs inside an extracted zip archive against Steam's latest manifest ID
    and the locally installed depot file manifest IDs.

    Args:
        app_id: App ID string
        parsed_zip_data: Dictionary returned from ProcessZipTask().run(zip_path)
        is_update: Whether this operation is an expected game update (True) or a verify/repair (False)
        expected_gids: Optional per-depot live GIDs. When supplied they are the
            authority for that plan and the scalar latest-manifest cache is
            ignored (it stores only one depot and goes stale easily).
        require_expected: When True every key in ``expected_gids`` must also
            appear in the parsed bundle. Verify uses this so a partial bundle
            cannot silently leave an installed depot unchecked.

    Returns:
        Tuple of (is_valid: bool, warning_reason: str)
    """
    if not parsed_zip_data:
        return (False, "Parsed zip data is empty or invalid.")

    settings = get_settings()
    appid_str = str(app_id)
    latest_steam_id = settings.value(f"latest_steam_manifest_id/{appid_str}", "", type=str) if settings else ""

    # Read old installed manifest IDs from depots/{appid}.depot
    from utils.helpers import get_base_path
    depot_file = get_base_path() / "depots" / f"{appid_str}.depot"
    old_manifest_ids = set()
    if depot_file.exists():
        try:
            with open(depot_file, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line or ":" not in line:
                        continue
                    parts = line.split(":", 2)
                    if len(parts) >= 2:
                        old_manifest_ids.add(parts[1].strip())
        except Exception as e:
            logger.error(f"[ManifestVerifier] Error reading old depot file for comparison: {e}")

    # Extract new manifest IDs from parsed zip data
    new_manifests = parsed_zip_data.get("manifests", {})
    new_manifest_ids = set(new_manifests.values())

    # Check 1: when the caller supplies the live plan, compare each depot
    # against its own live GID. The scalar cache below is only a fallback for
    # callers that have no per-depot plan.
    if expected_gids:
        expected = {str(k): str(v) for k, v in expected_gids.items()}
        if require_expected:
            missing = sorted(did for did in expected if did not in new_manifests)
            if missing:
                return (False, f"Required depot manifests are missing: {', '.join(missing[:8])}.")
        mismatched = sorted(
            did for did, gid in expected.items()
            if did in new_manifests and str(new_manifests[did]) != gid
        )
        if mismatched:
            reason = (
                f"The downloaded manifest does not match the live Steam GID for "
                f"{len(mismatched)} depot(s): {', '.join(mismatched[:8])}."
            )
            logger.warning(f"[ManifestVerifier] AppID {appid_str}: Stage 2 STALE — {reason}")
            return (False, reason)

    # Check 1b: fallback scalar cache when no live per-depot plan was supplied.
    if not expected_gids and latest_steam_id and latest_steam_id not in new_manifest_ids:
        reason = f"The downloaded manifest does not contain the latest Steam manifest ID ({latest_steam_id})."
        logger.warning(f"[ManifestVerifier] AppID {appid_str}: Stage 2 STALE — {reason}")
        return (False, reason)

    # Check 2: If all new manifest IDs are identical to the old ones (and there are old ones)
    # ONLY warn if an update was expected (is_update is True). When verifying/repairing, identical manifests are expected!
    if is_update and old_manifest_ids and new_manifest_ids.issubset(old_manifest_ids):
        reason = "The downloaded manifest is identical to the currently installed version."
        logger.warning(f"[ManifestVerifier] AppID {appid_str}: Stage 2 STALE — {reason}")
        return (False, reason)

    logger.info(f"[ManifestVerifier] AppID {appid_str}: Stage 2 FRESH — Extracted zip manifest matches expected Steam build.")
    return (True, "")
