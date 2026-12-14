"""Pure validate-button operation decision for Game Details.

The operation is decided from install/branch/manifest state only; the
button label is rendered separately (``validate_operation_label``) so UI
wording -- including a branch name containing words like "Verify" or
"Update" -- can never change what clicking the button does.
"""

from enum import Enum


class ValidateOperation(str, Enum):
    NONE = "none"
    FETCHING = "fetching"
    VERIFY_BUILD = "verify_build"  # AT0-M special mode (disabled)
    INSTALL_GAME = "install_game"
    INSTALL_BRANCH = "install_branch"
    VERIFY_PINNED = "verify_pinned"
    DOWNLOAD_UPDATE = "download_update"
    REFRESH_MANIFESTS = "refresh_manifests"
    VERIFY_REPAIR = "verify_repair"


def decide_validate_operation(
    *,
    is_installed: bool,
    pinned: bool = False,
    has_cache: bool = False,
    has_keys: bool = False,
    same_branch: bool = True,
    update_available: bool = False,
    is_vapor: bool = False,
    is_fetching: bool = False,
) -> ValidateOperation:
    """Pick the validate-button operation from state (precedence preserved).

    Order mirrors the historical button: fetching and AT0-M first, then
    not-installed, pinned cache, other-branch install, available update,
    missing manifest/keys refresh, and finally plain verify & repair.
    """
    if is_fetching:
        return ValidateOperation.FETCHING
    if is_vapor:
        return ValidateOperation.VERIFY_BUILD
    if not is_installed:
        return ValidateOperation.INSTALL_GAME
    is_missing = (not has_cache) or (not has_keys)
    if pinned and has_cache and not is_missing:
        return ValidateOperation.VERIFY_PINNED
    if not same_branch:
        return ValidateOperation.INSTALL_BRANCH
    if update_available:
        return ValidateOperation.DOWNLOAD_UPDATE
    if is_missing:
        return ValidateOperation.REFRESH_MANIFESTS
    return ValidateOperation.VERIFY_REPAIR


def validate_operation_label(
    operation,
    *,
    branch: str = "",
    branch_bid: str = "",
    latest_bid: str = "",
) -> str:
    """Render the button text for an operation (display only, never input)."""
    try:
        op = ValidateOperation(operation)
    except (ValueError, TypeError):
        op = ValidateOperation.VERIFY_REPAIR
    if op is ValidateOperation.FETCHING:
        return "Fetching..."
    if op is ValidateOperation.VERIFY_BUILD:
        return "Verify Build"
    if op is ValidateOperation.INSTALL_GAME:
        return "Install Game"
    if op is ValidateOperation.INSTALL_BRANCH:
        label = f"Install {branch or 'public'}"
        if branch_bid:
            label += f" ({branch_bid})"
        # Button text only: escape '&' (e.g. in a branch name) for display.
        return label.replace("&", "&&")
    if op is ValidateOperation.VERIFY_PINNED:
        return "Verify Pinned Build"
    if op is ValidateOperation.DOWNLOAD_UPDATE:
        bid = latest_bid or branch_bid
        return f"Download Update ({bid})" if bid else "Download Update"
    if op is ValidateOperation.REFRESH_MANIFESTS:
        return "Refresh Manifests"
    # Button display text: Qt reads a single '&' as a mnemonic, which used to
    # render as "Verify_Repair". "&&" shows one literal ampersand. (Dialog
    # titles never show this string, so window titles are unaffected.)
    return "Verify && Repair"


def busy_operation_label(operation) -> str:
    """Transient text shown while the chosen operation starts."""
    try:
        op = ValidateOperation(operation)
    except (ValueError, TypeError):
        op = ValidateOperation.VERIFY_REPAIR
    if op in (ValidateOperation.INSTALL_GAME, ValidateOperation.INSTALL_BRANCH):
        return "Starting Installation..."
    if op is ValidateOperation.DOWNLOAD_UPDATE:
        return "Preparing Update..."
    if op is ValidateOperation.REFRESH_MANIFESTS:
        return "Refreshing Manifests..."
    return "Verifying..."


def is_verify_operation(operation) -> bool:
    """True when the operation verifies files in place (vs. install/update/fetch)."""
    try:
        op = ValidateOperation(operation)
    except (ValueError, TypeError):
        return False
    return op in (ValidateOperation.VERIFY_REPAIR, ValidateOperation.VERIFY_PINNED)


__all__ = [
    "ValidateOperation",
    "decide_validate_operation",
    "validate_operation_label",
    "busy_operation_label",
    "is_verify_operation",
]
