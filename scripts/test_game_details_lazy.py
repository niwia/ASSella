#!/usr/bin/env python3
"""Lazy Game Details tabs: hidden pages build only on first selection.

Real ``GameDetailsDialogV2`` (Info eager, every other tab a holder at a
stable stacked index) with fake external effects, following the fixture
pattern of ``scripts/benchmark_ui_responsiveness.py``:

* HOME/XDG/TMPDIR are forced into a per-run sandbox under
  ``.test_custom_work/`` and a minimal fake Steam library is seeded there;
* ``subprocess.run``/``Popen`` are recording fakes and
  ``urllib.request.urlopen``/``socket.create_connection`` raise;
* SteamDB cache/solver/fetch, workshop availability/scan, the lua.tools
  fixes fetch, the achievements loader, ticket status reads, branch
  fetching and the desktop-shortcut check are counting fakes patched on
  their defining modules (all of them are imported lazily by the dialog).

Asserts: no hidden-tab builder/cache/solver/fetch work at open, stable
stacked indices, each page builds exactly once on first selection (and a
failed build retries cleanly), late callbacks are guarded, theme updates
reach unbuilt pages without building them, close builds nothing, and the
relocated Tools/Builds pages (and their contents) are actually visible
with real geometry on selection/re-selection and hidden on Info.

Set DETAILS_SCREEN_DIR to also save screenshots of the visible Tools and
Builds tabs there.

    PYTHONPATH=src QT_QPA_PLATFORM=offscreen python3 scripts/test_game_details_lazy.py
"""

import atexit
import os
import shutil
import subprocess
import sys
import time
import traceback
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Disk-isolated HOME/XDG/TMPDIR under .test_custom_work, before any app import.
WORK_ROOT = REPO_ROOT / ".test_custom_work" / f"game_details_lazy_{os.getpid()}"
if WORK_ROOT.exists():
    shutil.rmtree(WORK_ROOT, ignore_errors=True)
for _sub in ("home/.config", "home/.local/share", "home/.cache",
             "xdg_data", "xdg_cache", "runtime", "tmp"):
    (WORK_ROOT / _sub).mkdir(parents=True, exist_ok=True)
HOME = WORK_ROOT / "home"
os.environ["HOME"] = str(HOME)
os.environ["XDG_CONFIG_HOME"] = str(HOME / ".config")
os.environ["XDG_DATA_HOME"] = str(WORK_ROOT / "xdg_data")
os.environ["XDG_CACHE_HOME"] = str(WORK_ROOT / "xdg_cache")
os.environ["XDG_RUNTIME_DIR"] = str(WORK_ROOT / "runtime")
os.environ["TMPDIR"] = str(WORK_ROOT / "tmp")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
atexit.register(shutil.rmtree, WORK_ROOT, ignore_errors=True)

_failures = []
PASSED = 0
counters = Counter()
net_calls = Counter()


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
        print(f"  [ok] {label}")
    else:
        _failures.append(label)
        print(f"  [FAIL] {label}")
    return bool(cond)


def pump_until(app, cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    app.processEvents()
    try:
        return bool(cond())
    except Exception:
        return False


def pump_for(app, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()


def seed_steam_fixture():
    """Minimal fake Steam library (mirrors the benchmark fixture)."""
    lib = HOME / "fake-steam-library"
    steamapps = lib / "steamapps"
    (steamapps / "common" / "BenchGame").mkdir(parents=True, exist_ok=True)
    (steamapps / "common" / "BenchGame" / "bench.exe").write_bytes(b"fake")
    (steamapps / "appmanifest_480.acf").write_text(
        '"AppState"\n{\n\t"appid"\t\t"480"\n\t"name"\t\t"Spacewar"\n'
        '\t"installdir"\t\t"BenchGame"\n\t"StateFlags"\t\t"4"\n}\n'
    )
    steam_root = HOME / ".steam" / "steam"
    (steam_root / "steamapps").mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n}\n' % lib
    )
    (HOME / ".local" / "share" / "Steam").mkdir(parents=True, exist_ok=True)
    return lib


def install_offline_guards():
    def _fake_run(cmd, *args, **kwargs):
        net_calls["subprocess.run"] += 1
        return subprocess.CompletedProcess(cmd, 0, "", "")

    class _FakePopen:
        def __init__(self, cmd, *args, **kwargs):
            net_calls["subprocess.Popen"] += 1
            self.args = cmd
            self.returncode = 0
            self.pid = 0
            import io

            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, input=None, timeout=None):
            return b"", b""

        def kill(self):
            pass

        def terminate(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    subprocess.run = _fake_run
    subprocess.Popen = _FakePopen

    import socket
    import urllib.request

    def _blocked_urlopen(*args, **kwargs):
        net_calls["urllib.urlopen"] += 1
        raise OSError("offline test: network disabled")

    def _blocked_create_connection(*args, **kwargs):
        net_calls["socket.create_connection"] += 1
        raise OSError("offline test: network disabled")

    urllib.request.urlopen = _blocked_urlopen
    socket.create_connection = _blocked_create_connection


def install_fakes():
    """Patch external effects + count page builders on their defining modules."""
    # Stub core.steam_api before anything imports it: the real module pulls in
    # the steam-client/Cryptodome native stack, which this test never needs.
    # The Info tab only calls get_app_branches from it (lazily).
    import types

    steam_api_stub = types.ModuleType("core.steam_api")

    def _fake_branches(appid, force_refresh=False):
        counters["branches_fetch"] += 1
        return {"public": {"buildid": "123456"}}

    steam_api_stub.get_app_branches = _fake_branches
    sys.modules["core.steam_api"] = steam_api_stub

    import ui.dialogs.gamelibrary_v2 as g2

    for key, name in (
        ("build_builds", "init_builds_tab"),
        ("build_tools", "init_tools_tab"),
        ("build_workshop", "init_workshop_tab"),
        ("build_tickets", "init_tickets_tab"),
        ("build_luafix", "init_luafix_tab"),
        ("build_achievements", "init_achievements_tab"),
    ):
        orig = getattr(g2, name)

        def _counting(dialog, _orig=orig, _key=key):
            counters[_key] += 1
            return _orig(dialog)

        setattr(g2, name, _counting)

    def _fake_scan(dialog):
        counters["workshop_scan"] += 1
        dialog._on_workshop_mods_scanned([])

    g2.scan_workshop_mods_async = _fake_scan

    def _fake_achievements_loader(dialog):
        # Replicates the real loader's once-only guard (it sets
        # _achievements_fetch_requested on the dialog) without the thread.
        if getattr(dialog, "_achievements_fetch_requested", False):
            return
        dialog._achievements_fetch_requested = True
        counters["achievements_loader"] += 1

    g2.ensure_achievements_loaded = _fake_achievements_loader

    # SteamDB: cache read, solver probes, patchnotes fetch.
    import core.steamdb_scraper as sdb

    def _fake_get_builds_with_age(self, appid):
        counters["builds_cache_read"] += 1
        return ([{
            "buildid": "123456", "title": "Update 123456",
            "date": "2024-01-01", "time": "00:00",
        }], 5.0)

    sdb.SteamDBBuildsCache.get_builds_with_age = _fake_get_builds_with_age

    def _fake_get_patchnotes(self, aid, limit=50):
        counters["builds_fetch"] += 1
        return []

    sdb.SteamDBScraper.get_patchnotes = _fake_get_patchnotes

    def _probe(name, value):
        def _fn(*args, **kwargs):
            counters[f"solver_{name}"] += 1
            return value

        return staticmethod(_fn)

    sdb.ByparrManager.find_byparr_dir = _probe("find_dir", Path("/fake/byparr"))
    sdb.ByparrManager.is_custom_service = _probe("custom", False)
    sdb.ByparrManager.is_available = _probe("available", True)
    sdb.has_curl_cffi = lambda: (counters.update({"solver_curl": 1}), True)[1]

    # Workshop availability probe (must stay unused at open and after).
    import utils.workshop_helpers as ws_helpers

    def _fake_ws_available(*args, **kwargs):
        counters["workshop_availability"] += 1

    ws_helpers.check_game_workshop_available_async = _fake_ws_available

    # Desktop shortcut existence check used by the Tools builder.
    from utils import desktop_shortcuts

    desktop_shortcuts.has_shortcut = lambda appid: (
        counters.update({"desktop_check": 1}), False)[1]

    # Ticket status reads used by the Tickets builder.
    import ui.dialogs.game_details.tickets_tab as tickets_mod

    def _fake_ticket_status(appid):
        counters["ticket_status"] += 1
        return {"exists": False, "steam_id": None, "updated_at": None}

    def _fake_ticket_verify(appid):
        counters["ticket_status"] += 1
        return {"sls_active": False, "base64_valid": False, "installed": False,
                "working": False, "message": "fake"}

    tickets_mod.get_ticket_status = _fake_ticket_status
    tickets_mod.verify_ticket_activation = _fake_ticket_verify

    # lua.tools: session check + fixes fetch (worker-thread, delayed).
    from core.lua_tools_api import LuaToolsAPI

    LuaToolsAPI.is_authenticated = staticmethod(lambda allow_cached=True: True)

    def _fake_get_game_fixes(appid, force_refresh=False):
        counters["luafix_fetch"] += 1
        time.sleep(0.05)
        return {"success": True, "fixes": [{
            "id": "fix1", "title": "Lazy Fix One", "fixFilename": "fix.zip",
            "tags": [], "createdAt": "2024-01-01", "description": "fake fix",
        }]}

    LuaToolsAPI.get_game_fixes = staticmethod(_fake_get_game_fixes)
    return g2


def snapshot():
    return dict(counters)


def lazy_state(dlg):
    return {idx: entry["built"] for idx, entry in dlg._lazy_pages.items()}


def holder_child_count(dlg, idx):
    layout = dlg._lazy_pages[idx]["holder"].layout()
    return layout.count() if layout is not None else 0


def holder_child(dlg, idx):
    layout = dlg._lazy_pages[idx]["holder"].layout()
    item = layout.itemAt(0) if layout is not None and layout.count() else None
    return item.widget() if item is not None else None


def widget_visibly_sized(widget):
    """Actually visible (not just existing) with a non-empty rendered size."""
    return (
        widget is not None
        and widget.isVisible()
        and widget.width() > 0
        and widget.height() > 0
        and not widget.rect().isEmpty()
    )


def capture_details_screenshot(dlg, name):
    """Save a dialog screenshot iff DETAILS_SCREEN_DIR is set (opt-in)."""
    shot_dir = os.environ.get("DETAILS_SCREEN_DIR", "").strip()
    if not shot_dir:
        return
    label = f"DETAILS_SCREEN_DIR screenshot saved for {name}"
    try:
        out_dir = Path(shot_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"game_details_{name}.png"
        pixmap = dlg.grab()
        check(
            not pixmap.isNull()
            and pixmap.save(str(path))
            and path.is_file()
            and path.stat().st_size > 0,
            label,
        )
    except Exception:
        traceback.print_exc()
        check(False, label)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QWidget

    app = QApplication.instance() or QApplication([])
    lib = seed_steam_fixture()
    install_offline_guards()
    g2 = install_fakes()

    from utils.settings import get_settings

    settings = get_settings()
    for key, value in (
        ("enable_workshop_downloader", True),
        ("enable_slsah_cheevos", True),
        ("luatools_show_fixes", True),
        ("enable_adaptive_game_theming", True),
    ):
        settings.setValue(key, value)
    settings.sync()

    class FakeParent(QWidget):
        accent_color = "#a1c9fd"
        background_color = "#111318"

        def __init__(self):
            super().__init__()
            self.main_window = None
            self.fetch_calls = []

        def _fetch_game_manifest(self, *args, **kwargs):
            self.fetch_calls.append((args, kwargs))

    parent = FakeParent()
    game_data = {
        "appid": "480",
        "game_name": "Spacewar Lazy Fixture",
        "install_path": str(lib / "steamapps" / "common" / "BenchGame"),
        "library_path": str(lib),
        "buildid": "123456",
        "latest_buildid": "123456",
        "size_on_disk": 1024 * 1024,
        "update_status": "up_to_date",
    }

    live = []

    # ------------------------------------------------------------------
    print("=== open: Info eager, hidden pages untouched ===")
    dlg = g2.GameDetailsDialogV2(parent, dict(game_data))
    live.append(dlg)
    dlg.show()
    app.processEvents()
    pump_for(app, 0.3)

    label_idx = {label: idx for label, idx in dlg._pages_info}
    initial_count = dlg.stacked.count()
    check(initial_count == len(dlg._pages_info) == len(dlg._tab_buttons),
          "stacked/buttons/pages counts agree at open")
    check(dlg.stacked.currentIndex() == 0 and hasattr(dlg, "validate_btn"),
          "Info is eager and current at open")
    check(all(not built for built in lazy_state(dlg).values())
          and all(holder_child_count(dlg, i) == 0 for i in dlg._lazy_pages),
          "every hidden page is an empty holder at open")
    for key in ("build_builds", "build_tools", "build_workshop", "build_tickets",
                "build_luafix", "build_achievements", "builds_cache_read",
                "builds_fetch", "workshop_scan", "workshop_availability",
                "luafix_fetch", "achievements_loader", "ticket_status",
                "solver_find_dir", "solver_custom", "solver_curl", "solver_available"):
        check(counters[key] == 0, f"no hidden-tab work at open: {key} == 0 (got {counters[key]})")
    check(dlg._cached_builds is None, "builds cache not read at open (_cached_builds is None)")
    check(dlg.ws_tab_btn.isVisible(), "Workshop tab button shown from local conditions")
    check(hasattr(dlg, "luafix_tab_btn") and dlg.luafix_tab_btn.isVisible(),
          "LuaFix tab button shown when lua.tools is available")

    # ------------------------------------------------------------------
    print("=== theme update before visiting hidden tabs builds nothing ===")
    before = snapshot()
    dlg._apply_dynamic_accent(QColor("#ff4500"))
    app.processEvents()
    check(dlg.accent_color.lower() == "#ff4500", "accent updated before any hidden visit")
    check(snapshot() == before, "theme update triggered no builder/fetch work")
    check("#ff4500" in dlg._tab_buttons[0].styleSheet().lower(),
          "active Info tab restyled with the new accent")

    # ------------------------------------------------------------------
    print("=== first selection builds once; indices stable ===")
    tools_idx = label_idx["Tools"]
    dlg._switch_tab(tools_idx)
    pump_for(app, 0.3)  # desktop-shortcut check thread
    check(counters["build_tools"] == 1 and dlg.stacked.currentIndex() == tools_idx,
          "Tools built once on first selection")
    check(dlg.stacked.count() == initial_count and holder_child_count(dlg, tools_idx) == 1,
          "Tools page relocated into its holder, count stable")
    check(hasattr(dlg, "choose_depots_btn"), "Tools widgets exist after build")
    tools_child = holder_child(dlg, tools_idx)
    check(widget_visibly_sized(tools_child)
          and widget_visibly_sized(dlg.choose_depots_btn),
          "Tools holder child and contents actually visible with geometry after selection pump")
    capture_details_screenshot(dlg, "tools")
    check(counters["build_builds"] == 0 and counters["build_tickets"] == 0
          and counters["luafix_fetch"] == 0,
          "unvisited tabs still untouched after Tools build")
    dlg._switch_tab(0)
    pump_for(app, 0.1)
    check(tools_child is not None and not tools_child.isVisible()
          and not dlg.choose_depots_btn.isVisible(),
          "Tools holder child and contents hidden while Info is selected")
    dlg._switch_tab(tools_idx)
    pump_for(app, 0.1)
    check(counters["build_tools"] == 1 and holder_child(dlg, tools_idx) is tools_child,
          "Tools not rebuilt on re-selection (same widget)")
    check(widget_visibly_sized(tools_child)
          and widget_visibly_sized(dlg.choose_depots_btn),
          "Tools holder child and contents actually visible again on re-selection after Info")
    capture_details_screenshot(dlg, "tools_reselect")

    builds_idx = label_idx["Builds"]
    dlg._switch_tab(builds_idx)
    pump_for(app, 0.3)
    check(counters["build_builds"] == 1, "Builds built once on first selection")
    check(counters["builds_cache_read"] == 1, "builds cache read exactly once, at first Builds visit")
    check(counters["solver_find_dir"] >= 1, "solver probed at first Builds visit, not at open")
    check(counters["builds_fetch"] == 0, "cached+current builds: no SteamDB fetch")
    check(len(getattr(dlg, "_build_cards", [])) == 1
          and dlg.builds_center_stack.currentIndex() == 1,
          "cached build card populated and shown")
    builds_child = holder_child(dlg, builds_idx)
    build_card = dlg._build_cards[0][0] if getattr(dlg, "_build_cards", None) else None
    check(widget_visibly_sized(builds_child)
          and widget_visibly_sized(dlg.builds_center_stack)
          and widget_visibly_sized(build_card),
          "Builds holder child and contents actually visible with geometry after selection pump")
    capture_details_screenshot(dlg, "builds")
    dlg._switch_tab(0)
    pump_for(app, 0.1)
    check(builds_child is not None and build_card is not None
          and not builds_child.isVisible()
          and not dlg.builds_center_stack.isVisible()
          and not build_card.isVisible(),
          "Builds holder child and contents hidden while Info is selected")
    dlg._switch_tab(builds_idx)
    pump_for(app, 0.3)
    check(counters["build_builds"] == 1 and counters["builds_cache_read"] == 1,
          "Builds not rebuilt/re-read on re-selection")
    check(widget_visibly_sized(builds_child)
          and widget_visibly_sized(dlg.builds_center_stack)
          and widget_visibly_sized(build_card),
          "Builds holder child and contents actually visible again on re-selection after Info")
    capture_details_screenshot(dlg, "builds_reselect")

    before = snapshot()
    dlg._apply_dynamic_accent(QColor("#00ff00"))
    check(dlg.accent_color.lower() == "#00ff00"
          and "#00ff00" in dlg._tab_buttons[builds_idx].styleSheet().lower(),
          "theme update restyles the active built tab")
    check(snapshot() == before, "theme update on a built tab rebuilds nothing")

    tickets_idx = label_idx["Tickets"]
    dlg._switch_tab(tickets_idx)
    check(counters["build_tickets"] == 1 and counters["ticket_status"] >= 1,
          "Tickets built once on first selection (status read then, not at open)")
    dlg._switch_tab(0)
    dlg._switch_tab(tickets_idx)
    check(counters["build_tickets"] == 1, "Tickets not rebuilt on re-selection")

    ws_idx = label_idx["Workshop"]
    dlg._switch_tab(ws_idx)
    pump_for(app, 0.3)
    check(counters["build_workshop"] == 1 and counters["workshop_scan"] == 1,
          "Workshop built and scanned once on first selection")
    check(counters["workshop_availability"] == 0, "workshop availability probe never ran")
    ws_labels = [w for w in dlg.findChildren(QLabel)
                 if "Installed Workshop Mods" in w.text()]
    check(bool(ws_labels) and "#00ff00" in ws_labels[0].styleSheet().lower(),
          "page built after theme change uses the new accent")
    dlg._switch_tab(0)
    dlg._switch_tab(ws_idx)
    check(counters["build_workshop"] == 1 and counters["workshop_scan"] == 1,
          "Workshop not rebuilt/re-scanned on re-selection")

    if "Achievements" in label_idx:
        ach_idx = label_idx["Achievements"]
        dlg._switch_tab(ach_idx)
        check(counters["build_achievements"] == 1 and counters["achievements_loader"] == 1,
              "Achievements built + loader started once on first selection")
        dlg._switch_tab(0)
        dlg._switch_tab(ach_idx)
        check(counters["build_achievements"] == 1 and counters["achievements_loader"] == 1,
              "Achievements not rebuilt/re-loaded on re-selection")

    luafix_idx = label_idx.get("LuaFix", getattr(dlg, "luafix_page_index", None))
    check(luafix_idx is not None, "LuaFix page present in fixture")
    if luafix_idx is not None:
        dlg._switch_tab(luafix_idx)
        check(counters["build_luafix"] == 1, "LuaFix built once on first selection")
        ok = pump_until(
            app,
            lambda: any(b.text() == "Apply Fix" for b in dlg.findChildren(QPushButton)),
            timeout=10.0,
        )
        check(ok and counters["luafix_fetch"] == 1,
              "LuaFix fetch ran once on first selection and rendered a fix")
        dlg._switch_tab(0)
        dlg._switch_tab(luafix_idx)
        check(counters["build_luafix"] == 1 and counters["luafix_fetch"] == 1,
              "LuaFix not rebuilt/re-fetched on re-selection")

    dlg._switch_tab(0)
    check(dlg.stacked.count() == initial_count
          and all(lazy_state(dlg).values()),
          "all fixture pages built once, stacked count still stable")

    # ------------------------------------------------------------------
    print("=== second dialog: callback guard, failed-build retry, safe close ===")
    import logging

    dlg2 = g2.GameDetailsDialogV2(parent, dict(game_data))
    live.append(dlg2)
    check(dlg2.stacked.count() == initial_count
          and all(not b for b in lazy_state(dlg2).values()),
          "second dialog also opens with every hidden page unbuilt")

    builds_before = counters["build_builds"]
    try:
        dlg2._on_builds_loaded([])  # late-style callback before first visit
        callback_ok = True
    except Exception:
        traceback.print_exc()
        callback_ok = False
    check(callback_ok and dlg2._lazy_pages[builds_idx]["built"]
          and counters["build_builds"] == builds_before + 1
          and dlg2.stacked.count() == initial_count,
          "builds-loaded callback before first visit builds the page safely, indices stable")

    entry = dlg2._lazy_pages[tools_idx]
    real_build = entry["build"]

    def failing_build():
        dlg2.stacked.addWidget(QWidget())
        raise RuntimeError("synthetic build failure")

    entry["build"] = failing_build
    v2_logger = logging.getLogger("ui.dialogs.gamelibrary_v2")
    old_level = v2_logger.level
    v2_logger.setLevel(logging.CRITICAL)
    try:
        dlg2._switch_tab(tools_idx)
    finally:
        v2_logger.setLevel(old_level)
    check(not entry["built"] and dlg2.stacked.count() == initial_count
          and holder_child_count(dlg2, tools_idx) == 0,
          "failed build leaves an empty holder and stable indices (retryable)")
    entry["build"] = real_build
    dlg2._switch_tab(tools_idx)
    pump_for(app, 0.3)
    check(entry["built"] and dlg2.stacked.count() == initial_count
          and hasattr(dlg2, "choose_depots_btn"),
          "Tools build retries cleanly after a failure")

    before = snapshot()
    built_before = lazy_state(dlg2)
    dlg2.close()
    pump_for(app, 0.3)
    check(snapshot() == before and lazy_state(dlg2) == built_before,
          "close with unbuilt pages builds/scans/fetches nothing")

    # ------------------------------------------------------------------
    print("=== close the main dialog ===")
    before = snapshot()
    built_before = lazy_state(dlg)
    dlg.close()
    ok = pump_until(app, lambda: not dlg.isVisible(), timeout=5.0)
    check(ok and snapshot() == before and lazy_state(dlg) == built_before,
          "main dialog closes without building anything")

    # Let showEvent's deferred fit timers fire while the dialogs still exist,
    # then tear down.
    pump_for(app, 1.4)
    for d in live:
        try:
            d.deleteLater()
        except Exception:
            pass
    parent.deleteLater()
    pump_for(app, 0.3)

    print()
    if _failures:
        print(f"FAILED ({len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        print(f"  counters: {dict(counters)}")
        print(f"  net calls: {dict(net_calls)}")
        return 1
    print(f"ALL GAME DETAILS LAZY TESTS PASSED ({PASSED} checks)")
    print(f"  counters: {dict(counters)}")
    print(f"  net calls: {dict(net_calls)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
