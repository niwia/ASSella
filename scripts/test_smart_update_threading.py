#!/usr/bin/env python3
"""Regression checks for Smart Update UI-thread handling.

SmartUpdateTask performs live PICS and manifest generation. It must run off
the GUI thread, its signal callbacks must come back through the main-thread
bridge, and a terminal failure must release the duplicate-request guard.

    python3 scripts/test_smart_update_threading.py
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
    from ui.dialogs.library.actions import LibraryActionsMixin

    QApplication.instance() or QApplication([])

    source = (SRC_DIR / "ui" / "dialogs" / "library" / "actions.py").read_text()

    print("=== SmartUpdateTask runs off the GUI thread ===")
    check("self.executor.submit(_run_task)" in source,
          "the task is submitted to the executor")
    check(source.count("task.run()") == 1,
          "the blocking run exists once, inside the submitted worker")
    for signal in ("progress", "finished", "needs_keys", "provider_error", "pics_error"):
        check(f"task.{signal}.connect(_post_{signal})" in source,
              f"{signal} callbacks are forwarded to the GUI thread")
    for callback in ("_on_progress", "_on_finished", "_on_needs_keys",
                     "_on_provider_error", "_on_pics_error"):
        check(f"post_to_main_thread({callback}" in source,
              f"{callback} is posted through the main-thread bridge")

    print("=== a terminal failure releases the duplicate guard ===")
    owner = object.__new__(LibraryActionsMixin)
    owner._active_fetches = {"123"}

    class _Button:
        def set_loading(self, _loading):
            pass

        def setEnabled(self, _enabled):
            pass

        def setToolTip(self, _text):
            pass

    class _Dialog:
        validate_btn = _Button()

    import ui.dialogs.game_details.info_tab as info_tab
    seen = []
    original = info_tab.update_validate_button

    def _fake_update(dialog):
        seen.append(str(getattr(dialog, "appid", "")))
        check("123" not in owner._active_fetches,
              "the guard is cleared before the label is recomputed")

    info_tab.update_validate_button = _fake_update
    try:
        LibraryActionsMixin._reset_smart_button(owner, _Dialog(), app_id="123")
    finally:
        info_tab.update_validate_button = original

    check("123" not in owner._active_fetches, "the app is no longer marked in flight")
    check(len(seen) == 1, "the button label was recomputed once")
    check("_reset_smart_button(dialog, app_id=app_id)" in source,
          "failure dialogs pass the app id through the reset helper")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for failure in _failures:
            print(f"  - {failure}")
        return 1
    print(f"ALL SMART UPDATE THREADING TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())