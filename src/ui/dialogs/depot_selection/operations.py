"""Stable depot-selection operation ids and their user-facing labels.

Callers pass an operation (enum member or its stable string id) as the
``operation`` kwarg; the selector resolves it once, before building any UI,
into ``self._operation_label`` for its title and primary button. Unknown or
missing operations fall back to ``Download`` for compatibility with callers
that predate contextual operations. AT0-M registration deliberately has no
entry here: its legacy wording is unchanged.
"""

from enum import Enum


class DepotOperation(str, Enum):
    DOWNLOAD = "download"
    CONFIGURE = "configure"
    VERIFY = "verify"
    INSTALL_GAME = "install_game"
    APPLY_CHANGES = "apply_changes"
    INSTALL_UPDATE = "install_update"
    INSTALL_SELECTED_BUILD = "install_selected_build"


OPERATION_LABELS = {
    DepotOperation.DOWNLOAD: "Download",
    DepotOperation.CONFIGURE: "Save Selection",
    DepotOperation.VERIFY: "Verify & Repair",
    DepotOperation.INSTALL_GAME: "Install Game",
    DepotOperation.APPLY_CHANGES: "Apply Changes",
    DepotOperation.INSTALL_UPDATE: "Install Update",
    DepotOperation.INSTALL_SELECTED_BUILD: "Install Selected Build",
}

DEFAULT_OPERATION = DepotOperation.DOWNLOAD

_BY_NAME = {member.name.lower(): member for member in DepotOperation}
_BY_VALUE = {member.value: member for member in DepotOperation}


def operation_label(operation=None) -> str:
    """Resolve an enum member or stable string id to its label (default Download)."""
    if isinstance(operation, DepotOperation):
        return OPERATION_LABELS[operation]
    if operation is None:
        return OPERATION_LABELS[DEFAULT_OPERATION]
    text = str(operation).strip().lower()
    resolved = _BY_NAME.get(text) or _BY_VALUE.get(text) or DEFAULT_OPERATION
    return OPERATION_LABELS[resolved]
