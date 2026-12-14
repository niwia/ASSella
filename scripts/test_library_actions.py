#!/usr/bin/env python3
"""Test the rule that decides which window a library action's dialog sits on.

Game-library actions raise dialogs - the depot selector, the recommended-build
prompt, the build list - and when the game-details window is open the action was
started from it. A dialog centred on the library window *behind* the details
window can end up out of sight, so every one of them asks the same helper which
window to sit on.

The details window is a preference, never a requirement: the rule has to fall
back to the library window so a direct action from the Steam Library tab still
works (the "Library Action Dialog Independence" invariant in AGENTS.md). That
fallback is what keeps this fix from turning details-dialog users into a
privileged path.

    python3 scripts/test_library_actions.py
"""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return cond


def main() -> int:
    from PyQt6.QtWidgets import QApplication

    from ui.dialogs.library.actions import LibraryActionsMixin, _library_depot_operation

    QApplication.instance() or QApplication([])

    source = (SRC_DIR / "ui" / "dialogs" / "library" / "actions.py").read_text()

    # --------------------------------------------------------------------- rule
    print("=== which window a library dialog sits on ===")

    class Library:
        _details_dialog = None

    library = Library()
    check(LibraryActionsMixin._dialog_parent(library) is library,
          "with no details window open the dialog sits on the library window")

    details = object()
    library._details_dialog = details
    check(LibraryActionsMixin._dialog_parent(library) is details,
          "with the details window open the dialog sits on it instead")

    library._details_dialog = None
    check(LibraryActionsMixin._dialog_parent(library) is library,
          "a closed details window falls back to the library window")

    # ----------------------------------------------------- one rule, all sites
    print("=== every dialog in the mixin uses that one rule ===")
    check("def _dialog_parent" in source, "the mixin defines the rule once")
    check("self._details_dialog or self" in source,
          "the details window stays a preference, not a requirement")
    check("parent=self," not in source,
          "no dialog is parented straight to the library window any more")
    sites = source.count("self._dialog_parent()")
    check(sites >= 4, f"all {sites} dialog-raising sites ask the rule")

    # The depot selector is passed its parent positionally, so make sure that
    # call was not missed by only ever looking for the keyword form.
    check("self._dialog_parent()," in source,
          "the depot selection dialog's positional parent uses the rule too")

    # ------------------------------------------------- contextual operation
    print("=== contextual depot-selection operation labels ===")
    from ui.dialogs.depot_selection.operations import (
        DepotOperation,
        OPERATION_LABELS,
        operation_label,
    )

    expected_labels = [
        (DepotOperation.DOWNLOAD, "Download"),
        (DepotOperation.CONFIGURE, "Save Selection"),
        (DepotOperation.VERIFY, "Verify & Repair"),
        (DepotOperation.INSTALL_GAME, "Install Game"),
        (DepotOperation.APPLY_CHANGES, "Apply Changes"),
        (DepotOperation.INSTALL_UPDATE, "Install Update"),
        (DepotOperation.INSTALL_SELECTED_BUILD, "Install Selected Build"),
    ]
    for operation, label in expected_labels:
        check(OPERATION_LABELS[operation] == label and operation_label(operation) == label,
              f"{operation.value} labels as {label!r}")
    check(operation_label(None) == "Download", "no operation falls back to Download")
    check(operation_label("bogus") == "Download", "unknown operation falls back to Download")
    check(operation_label("verify") == "Verify & Repair", "stable string ids resolve")

    check(_library_depot_operation({"_is_verify": True}) is DepotOperation.VERIFY,
          "a verify job is Verify & Repair")
    check(_library_depot_operation({"_is_rollback": True}) is DepotOperation.INSTALL_SELECTED_BUILD,
          "a rollback job installs the selected build")
    check(_library_depot_operation({"update_status": "update_available"}) is DepotOperation.INSTALL_UPDATE,
          "an available update installs the update")
    check(_library_depot_operation({"install_path": "/games/x"}) is DepotOperation.APPLY_CHANGES,
          "an installed game applies changes")
    check(_library_depot_operation({}) is DepotOperation.INSTALL_GAME,
          "a fresh game installs the game")

    # Verify started from the library keeps the user's branch: the context
    # menu passes no branch, so _fetch resolves the saved selection and then
    # stamps it explicitly onto the job (and the verify host replays it).
    check("morrenus_api.get_selected_branch(app_id)" in source,
          "verify resolves the saved selected branch when none is passed")
    check('game_data["branch"] = branch' in source,
          "the resolved branch is stamped onto the verify job")
    check("branch=self._branch" in source,
          "the verify host carries its branch into the full fetch")

    build_ui_source = (SRC_DIR / "ui" / "dialogs" / "depot_selection" / "_mixins" / "build_ui.py").read_text()
    check('"Register to AT0-M" if is_atom' in build_ui_source,
          "AT0-M registration wording is unchanged")
    check(source.count("operation=") >= 3,
          "every Library depot-dialog caller passes a contextual operation")
    fetch_source = (SRC_DIR / "ui" / "dialogs" / "fetchmanifest.py").read_text()
    check("DepotOperation.INSTALL_GAME" in fetch_source,
          "fetch-manifest new downloads install the game")
    update_all_source = (SRC_DIR / "ui" / "main_window_mixins" / "update_all.py").read_text()
    check("DepotOperation.INSTALL_UPDATE" in update_all_source,
          "Update All passes the install-update operation")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL LIBRARY ACTION TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
