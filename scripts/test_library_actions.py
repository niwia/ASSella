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

    # -------------------------------------------------- verify host lifecycle
    print("=== verify host registry, heartbeat, and pause-cancel ===")
    import threading as _threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor as _TPE
    from unittest.mock import patch as _patch

    from PyQt6.QtCore import QObject as _QObject, pyqtSlot as _pyqtSlot

    from ui.dialogs.library import actions as _actions

    class _FakeSession:
        def __init__(self):
            self.cancel_calls = 0

        def cancel(self):
            self.cancel_calls += 1

    class _FakeBtn:
        def __init__(self):
            self.loading = []

        def set_loading(self, v):
            self.loading.append(v)

    class _StubDialog:
        def __init__(self):
            self.validate_btn = _FakeBtn()

    class _StubLibrary:
        def __init__(self):
            self._active_fetches = set()
            self.submitted = []
            self.cancelled_fetches = []

        def _submit_job(self, z, gd, dlg):
            self.submitted.append(z)

        def _handle_download_manifest(self, *a, **k):
            pass

        def _cancel_verify_fetch(self, app_id, dialog):
            self.cancelled_fetches.append(app_id)

    _lib = _StubLibrary()
    _dlg = _StubDialog()
    _host = _actions._LibraryVerifyHost(_lib, "480", "public", "Test", _dlg)
    _sess = _FakeSession()
    _host.attach_session(_sess)
    check(getattr(_lib, "_verify_hosts", None) == {_host},
          "attach_session registers host in library registry")
    _host.request_cancel()
    check(_sess.cancel_calls == 1, "request_cancel delegates to session.cancel")
    _host.heartbeat()
    check(_dlg.validate_btn.loading == [True], "heartbeat re-touches the loading button")
    _host.submit_local("bundle.zip", {})
    check(not _lib._verify_hosts and _lib.submitted == ["bundle.zip"],
          "submit_local unregisters host before submitting")

    _host2 = _actions._LibraryVerifyHost(_lib, "480", "public", "Test", _dlg)
    _host2.attach_session(_FakeSession())
    _host2.cancel()
    check(not _lib._verify_hosts and _lib.cancelled_fetches == ["480"],
          "cancel unregisters host")

    class _SignalLibrary(_QObject):
        def __init__(self):
            super().__init__()
            self.executor = _TPE(max_workers=2)

        @_pyqtSlot(object)
        def _run_on_main_thread(self, fn):
            fn()

    _app = QApplication.instance() or QApplication(["test-library-actions"])
    _silib = _SignalLibrary()
    _sidlg = _StubDialog()
    _sihost = _actions._LibraryVerifyHost(_silib, "480", "public", "Test", _sidlg)
    _done = _threading.Event()
    _result = []

    def _slow_work():
        _time.sleep(0.4)
        return "ok"

    def _on_done(res):
        _result.append(res)
        _done.set()

    with _patch.object(_actions, "HEARTBEAT_INTERVAL_S", 0.05):
        _sihost.run_async(_slow_work, _on_done)
        _deadline = _time.time() + 10
        while not _done.is_set() and _time.time() < _deadline:
            _app.processEvents()
            _time.sleep(0.01)
    check(_done.is_set() and _result == ["ok"], "run_async completes blocking work")
    check(len(_sidlg.validate_btn.loading) >= 1, "heartbeat fired during blocking work")
    _time.sleep(0.3)
    _app.processEvents()
    _beats = len(_sidlg.validate_btn.loading)
    _time.sleep(0.3)
    _app.processEvents()
    check(len(_sidlg.validate_btn.loading) == _beats, "heartbeat thread stopped after work")
    _silib.executor.shutdown(wait=True)

    from ui.dialogs.gamelibrary import GameLibraryDialog

    _order = []

    class _FakeHostRec:
        def request_cancel(self):
            _order.append("cancel")

    class _ExecSpy:
        def shutdown(self, wait=False, cancel_futures=False):
            _order.append(("shutdown", wait, cancel_futures))

    def _make_page():
        from types import SimpleNamespace

        page = SimpleNamespace()
        page._active_fetchers = {}
        page.search_timer = None
        page.executor = _ExecSpy()
        page._verify_hosts = {_FakeHostRec()}
        page._on_rating_updated = lambda *a: None
        return page

    def _pause(page):
        GameLibraryDialog._pause_for_embedded_hide(page)

    _order.clear()
    with _patch("core.ratings.unsubscribe_ratings", lambda fn: None):
        _pause(_make_page())
    check(_order == [("shutdown", False, True)],
          "plain tab-switch pause does NOT cancel verify hosts")

    _order.clear()
    _page = _make_page()
    _page.main_window = _StubDialog()
    _page.main_window._shell_shutting_down = True
    with _patch("core.ratings.unsubscribe_ratings", lambda fn: None):
        _pause(_page)
    check(_order == ["cancel", ("shutdown", False, True)],
          "app-quit pause cancels verify hosts before executor shutdown")

    _order.clear()
    _page = _make_page()
    _page._standalone_closing = True
    with _patch("core.ratings.unsubscribe_ratings", lambda fn: None):
        _pause(_page)
    check(_order == ["cancel", ("shutdown", False, True)],
          "standalone-close pause cancels verify hosts")

    _order.clear()
    _page = _make_page()
    _page._embedded_paused = True
    _page.main_window = _StubDialog()
    _page.main_window._shell_shutting_down = True
    with _patch("core.ratings.unsubscribe_ratings", lambda fn: None):
        _pause(_page)
    check(_order == ["cancel"],
          "quit from another tab (already paused) still cancels verify hosts")

    _gl_source = (SRC_DIR / "ui" / "dialogs" / "gamelibrary.py").read_text()
    check("_standalone_closing = True" in _gl_source,
          "standalone closeEvent marks _standalone_closing before pausing")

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
