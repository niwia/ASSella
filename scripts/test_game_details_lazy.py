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
with real geometry on selection/re-selection and hidden on Info. Also: the
title bar overlays the hero art (no separate strip, drag/double-click,
badge clearance, survives theme/logo rebuilds), the cover collapses with
real Info scrolling and restores at the top without resizing the dialog,
and the aside action column (branch → Open folder → SteamDB → move →
uninstall) shares one actual height/width with the SteamDB label exactly
"SteamDB" (Verify stays in the title row). Also: Denuvo/ProtonDB badges keep
their full height as one cluster (Denuvo directly left of ProtonDB) through
collapse and logo rebuilds, the game title shrinks slightly while scrolled
and restores at the top, the branch selector hides at <=1 real choice
(initial and after async refreshes, ownership gates preserved), and
row-mode tiles (SLSonline) show no focus underline while keeping focus.

Set DETAILS_SCREEN_DIR to also save screenshots of the populated Info tab
(and the visible Tools and Builds tabs) there.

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


def check_details_tabs(dialog):
    """details_tabs(): 8 flag combos, bound callables, stable order, no pages.

    ``dialog`` is the actual first ``GameDetailsDialogV2`` instance; merely
    accessing its bound builders/loaders must build nothing (the caller
    snapshots the counters around this check to assert that).
    """
    from dataclasses import FrozenInstanceError
    from itertools import product

    from ui.dialogs.game_details.tabs import DetailTab, details_tabs

    lazy = {"builds", "achievements", "workshop", "luafix"}

    def _bound(fn):
        return callable(fn) and getattr(fn, "__self__", None) is dialog

    def _noop(*_a, **_k):
        return None

    for has_depots, has_cheevos, has_luafix in product((False, True), repeat=3):
        expected = [("info", "Overview")]
        if has_depots:
            expected.append(("depots", "Depots"))
        expected += [("builds", "Builds"), ("tools", "Tools")]
        if has_cheevos:
            expected.append(("achievements", "Achievements"))
        expected += [("workshop", "Workshop"), ("tickets", "Tickets")]
        if has_luafix:
            expected.append(("luafix", "LuaFix"))
        specs = details_tabs(dialog, has_depots=has_depots, has_cheevos=has_cheevos,
                             has_luafix=has_luafix)
        tag = f"depots={has_depots} cheevos={has_cheevos} luafix={has_luafix}"
        check(isinstance(specs, tuple)
              and [(s.key, s.label) for s in specs] == expected,
              f"details_tabs[{tag}]: stable order")
        check(all(_bound(s.build) for s in specs),
              f"details_tabs[{tag}]: builders are bound dialog callables")
        check(all((s.on_select is None or _bound(s.on_select))
                  and (s.on_select is not None) == (s.key in lazy)
                  for s in specs),
              f"details_tabs[{tag}]: zero-arg loaders only on lazy keys")

    # Extras are appended after the built-ins, in caller order.
    extras = (DetailTab("extra_b", "Extra B", _noop),
              DetailTab("extra_a", "Extra A", _noop, _noop))
    specs = details_tabs(dialog, has_depots=True, has_cheevos=False,
                         has_luafix=False, extra_tabs=extras)
    check(len(specs) == 8 and [s.key for s in specs[-2:]] == ["extra_b", "extra_a"]
          and [s.label for s in specs[-2:]] == ["Extra B", "Extra A"],
          "details_tabs: extra_tabs appended after built-ins in order")

    # Duplicate keys are rejected with ValueError, including gated built-ins
    # whether their flag is currently ON (present) or OFF (reserved key).
    for key, flags in (
        ("info", dict(has_depots=False, has_cheevos=False, has_luafix=False)),
        ("depots", dict(has_depots=True, has_cheevos=False, has_luafix=False)),
        ("luafix", dict(has_depots=False, has_cheevos=False, has_luafix=True)),
        ("depots", dict(has_depots=False, has_cheevos=False, has_luafix=False)),
        ("achievements", dict(has_depots=False, has_cheevos=False, has_luafix=False)),
        ("luafix", dict(has_depots=False, has_cheevos=False, has_luafix=False)),
    ):
        try:
            details_tabs(dialog, extra_tabs=(DetailTab(key, "Dup", _noop),), **flags)
            rejected = False
        except ValueError:
            rejected = True
        check(rejected, f"details_tabs rejects duplicate key {key!r} flags={flags}")
    try:
        details_tabs(dialog, has_depots=False, has_cheevos=False, has_luafix=False,
                     extra_tabs=(DetailTab("dup", "One", _noop),
                                 DetailTab("dup", "Two", _noop)))
        rejected = False
    except ValueError:
        rejected = True
    check(rejected, "details_tabs rejects duplicate keys within extras")

    spec = details_tabs(dialog, has_depots=False, has_cheevos=False,
                        has_luafix=False)[0]
    try:
        spec.key = "mutated"
        frozen = spec.key == "info"
    except FrozenInstanceError:
        frozen = True
    check(frozen, "details_tabs records are frozen")


def check_validate_operations():
    """Pure operation decision + label rendering, independent of wording."""
    from ui.dialogs.game_details.operations import (
        ValidateOperation,
        busy_operation_label,
        decide_validate_operation,
        is_verify_operation,
        validate_operation_label,
    )

    op = decide_validate_operation(is_installed=True, has_cache=True, has_keys=True)
    check(op is ValidateOperation.VERIFY_REPAIR
          and validate_operation_label(op) == "Verify && Repair"
          and is_verify_operation(op),
          "operation: complete cache -> Verify && Repair (verify)")

    op = decide_validate_operation(
        is_installed=True, pinned=True, has_cache=True, has_keys=True)
    check(op is ValidateOperation.VERIFY_PINNED
          and validate_operation_label(op) == "Verify Pinned Build"
          and is_verify_operation(op),
          "operation: pinned with cache+keys -> Verify Pinned Build")

    op = decide_validate_operation(
        is_installed=True, pinned=True, has_cache=True, has_keys=False)
    check(op is ValidateOperation.REFRESH_MANIFESTS
          and validate_operation_label(op) == "Refresh Manifests"
          and not is_verify_operation(op)
          and busy_operation_label(op) == "Refreshing Manifests...",
          "operation: pinned but keys missing -> Refresh Manifests (not verify)")

    op = decide_validate_operation(
        is_installed=True, has_cache=True, has_keys=True, same_branch=False)
    check(op is ValidateOperation.INSTALL_BRANCH
          and validate_operation_label(op, branch="beta", branch_bid="222") == "Install beta (222)"
          and not is_verify_operation(op),
          "operation: other branch -> Install branch with build id")

    # Wording independence: a branch whose name contains button words must
    # not turn an install into a verify (previously substring-matched).
    op = decide_validate_operation(
        is_installed=True, has_cache=True, has_keys=True, same_branch=False)
    tricky = validate_operation_label(op, branch="verify-update-branch", branch_bid="7")
    check(op is ValidateOperation.INSTALL_BRANCH and not is_verify_operation(op)
          and busy_operation_label(op) == "Starting Installation..."
          and tricky == "Install verify-update-branch (7)",
          "operation: branch named like a verify/update label stays an install")

    op = decide_validate_operation(
        is_installed=True, has_cache=True, has_keys=True, update_available=True)
    check(op is ValidateOperation.DOWNLOAD_UPDATE
          and validate_operation_label(op, latest_bid="999") == "Download Update"
          and validate_operation_label(op) == "Download Update"
          and busy_operation_label(op) == "Preparing Update..."
          and not is_verify_operation(op),
          "operation: update available -> Download Update")

    op = decide_validate_operation(is_installed=False, update_available=True)
    check(op is ValidateOperation.INSTALL_GAME
          and validate_operation_label(op) == "Install Game",
          "operation: not installed -> Install Game (wins over update)")

    op = decide_validate_operation(is_installed=True, is_vapor=True)
    check(op is ValidateOperation.VERIFY_BUILD
          and validate_operation_label(op) == "Verify Build",
          "operation: AT0-M special mode -> Verify Build (disabled)")

    op = decide_validate_operation(is_installed=True, is_fetching=True)
    check(op is ValidateOperation.FETCHING
          and validate_operation_label(op) == "Fetching...",
          "operation: fetching branches -> Fetching...")

    op = decide_validate_operation(is_installed=True)
    check(op is ValidateOperation.REFRESH_MANIFESTS,
          "operation: no cache/keys -> Refresh Manifests")


def check_reconstruct_manifests():
    """Shared depotcache: only this game's depots, never overwrite, skip ambiguous."""
    import types as _types

    from ui.dialogs.game_details.info_tab import reconstruct_manifests_from_depotcache

    base = WORK_ROOT / "reconstruct_lib"
    install = base / "steamapps" / "common" / "Game"
    cache = base / "steamapps" / "depotcache"
    install.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    for name in (
        "230_111.manifest",    # known depot (installed), single -> import
        "999_111.manifest",    # unrelated game depot -> never import
        "231_111.manifest",    # ambiguous pair below -> skip
        "231_222.manifest",
        "232_999.manifest",    # installed record already pins 555 -> keep known
        "233_777.manifest",    # known via depot catalog -> import
        "234_888.manifest",    # known via selected_depots -> import
        "235_222.manifest",    # manifests already records 111 -> no overwrite
    ):
        (cache / name).write_bytes(b"manifest")

    game_data = {
        "install_path": str(install),
        "installed_depots": {
            "230": {},
            "231": {},
            "232": {"manifest": "555"},
            "235": {},
        },
        "depots": {"233": {"config": {"os": "windows"}}},
        "selected_depots": ["234"],
        "manifests": {"235": "111"},
    }
    fake_dialog = _types.SimpleNamespace(game_data=game_data)
    reconstruct_manifests_from_depotcache(fake_dialog)
    check(game_data.get("manifests") == {"235": "111", "230": "111", "233": "777", "234": "888"},
          f"reconstruct: imports only known unambiguous depots, never overwrites "
          f"(got {game_data.get('manifests')})")

    # No game-specific depot knowledge: nothing may be imported at all.
    game_data2 = {"install_path": str(install), "manifests": {}}
    reconstruct_manifests_from_depotcache(_types.SimpleNamespace(game_data=game_data2))
    check(game_data2.get("manifests") == {},
          "reconstruct: unknown depot ownership imports nothing")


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
    # ASSella-managed marker: the main fixture must resolve to the managed
    # tier so branch/verify/move/uninstall actions are actually offered.
    (steamapps / "common" / "BenchGame" / ".DepotDownloader").mkdir(parents=True, exist_ok=True)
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
            # Matches the fixture's current build id (game_data buildid), so
            # the cache counts as current and no SteamDB fetch is triggered.
            "buildid": "999999999", "title": "Update 999999999",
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

    # utils.depot_platforms is implemented separately; stub it only when
    # absent so the aside platform row has a faithful platforms_for_depot.
    try:
        import utils.depot_platforms  # noqa: F401
    except ImportError:
        _dp = types.ModuleType("utils.depot_platforms")

        def _platforms_for_depot(data):
            if not isinstance(data, dict):
                return ()
            raw_parts = [str(data.get("oslist") or "")]
            cfg = data.get("config")
            if isinstance(cfg, dict):
                raw_parts.append(str(cfg.get("os") or ""))
            raw_parts.append(str(data.get("os") or ""))
            text = " ".join(raw_parts).lower()
            found = []
            if "windows" in text or "win" in text:
                found.append("windows")
            if "linux" in text:
                found.append("linux")
            if "macos" in text or "macosx" in text or "mac" in text:
                found.append("macos")
            if "android" in text:
                found.append("android")
            if not found and "all" in text:
                found = ["windows", "linux"]
            return tuple(found)

        _dp.platforms_for_depot = _platforms_for_depot
        sys.modules["utils.depot_platforms"] = _dp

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
    from ui.theme import apply_palette
    apply_palette(app, "#a1c9fd", "#111318")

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
            # Representative offline cover art (gradient + shapes), served
            # from the image cache so captures show a populated hero.
            from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt
            from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPixmap

            art = QPixmap(920, 460)
            grad = QLinearGradient(0, 0, 920, 460)
            grad.setColorAt(0.0, QColor("#20304d"))
            grad.setColorAt(0.55, QColor("#3b5b8f"))
            grad.setColorAt(1.0, QColor("#7d5ba6"))
            painter = QPainter(art)
            painter.fillRect(art.rect(), grad)
            painter.setBrush(QColor(255, 255, 255, 36))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(620, 40, 260, 260)
            painter.drawEllipse(60, 250, 180, 180)
            painter.end()
            data = QByteArray()
            buffer = QBuffer(data)
            buffer.open(QIODevice.OpenModeFlag.WriteOnly)
            art.save(buffer, "PNG")
            buffer.close()
            self._image_cache = {"480": bytes(buffer.data())}

        def _fetch_game_manifest(self, *args, **kwargs):
            self.fetch_calls.append((args, kwargs))

    parent = FakeParent()
    game_data = {
        "appid": "480",
        "game_name": "Spacewar Lazy Fixture",
        "install_path": str(lib / "steamapps" / "common" / "BenchGame"),
        "library_path": str(lib),
        # ASSella-managed tier; build id above any real branch build in the
        # on-disk DB cache so the fixture reads consistently up to date.
        "source": "ACCELA",
        "buildid": "999999999",
        "latest_buildid": "999999999",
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

    print("=== validate operations (pure) + depotcache reconstruction ===")
    check_validate_operations()
    check_reconstruct_manifests()

    # Declaration check against the real first dialog: all 8 flag combos
    # must be pure attribute access, changing no builder/fetch counter.
    print("=== details_tabs: 8 flag combos on the first dialog, no pages built ===")
    before = snapshot()
    check_details_tabs(dlg)
    check(snapshot() == before,
          "details_tabs declaration checks built no pages (counters unchanged)")

    # ------------------------------------------------------------------
    print("=== child titlebar X + flat maximize; borderless hero badges ===")
    from PyQt6.QtCore import Qt

    from ui.assets import CLOSE, POWER_SVG
    from ui.dialogs.game_details import hero_header as hero_mod

    def _same_pixmap(a, b):
        ia, ib = a.toImage(), b.toImage()
        return ia.size() == ib.size() and all(
            ia.pixelColor(x, y) == ib.pixelColor(x, y)
            for y in range(ia.height()) for x in range(ia.width())
        )

    bar = dlg.title_bar
    close_px = bar.close_btn.icon().pixmap(16, 16)
    check(_same_pixmap(close_px, bar._build_svg_pixmap(CLOSE, bar._ink))
          and not _same_pixmap(close_px, bar._build_svg_pixmap(POWER_SVG, bar._ink)),
          "child titlebar close shows X (not power) on creation")
    bar.update_style()
    bar.update_accent_color(QColor(dlg.accent_color))
    close_px = bar.close_btn.icon().pixmap(16, 16)
    check(_same_pixmap(close_px, bar._build_svg_pixmap(CLOSE, bar._ink)),
          "child titlebar close still shows recolored X after style/accent update")
    check(bar.maximize_btn.isFlat()
          and not bar.maximize_btn.autoDefault()
          and not bar.maximize_btn.isDefault(),
          "maximize is flat and neither default nor autoDefault")
    _controls = [b for b in (bar.minimize_btn, bar.maximize_btn, bar.close_btn) if b]
    check(all(b.focusPolicy() == Qt.FocusPolicy.StrongFocus
              and not b.autoDefault() and not b.isDefault() for b in _controls),
          "titlebar controls are keyboard-focusable and never the default button")
    bar.maximize_btn.setFocus()
    app.processEvents()
    check(bar.maximize_btn.hasFocus(), "maximize takes keyboard focus")
    check("border: 1px solid #" not in bar.maximize_btn.styleSheet(), "focused maximize has no colored outline")

    try:
        import xml.etree.ElementTree as ET

        _svg_text = (REPO_ROOT / "src/res/icons/close.svg").read_text(encoding="utf-8")
        ET.fromstring(_svg_text)
        _svg_ok = True
    except Exception:
        _svg_ok = False
        _svg_text = ""
    check(_svg_ok and _svg_text.count("fill=") == 2,
          "close.svg is well-formed XML with no duplicate fill attribute")

    _sdb_sheet = dlg._steamdb_btn.styleSheet()
    check("border: 1px solid" not in _sdb_sheet and "border-color" not in _sdb_sheet
          and "border: none" in _sdb_sheet
          and ":hover" in _sdb_sheet and "#232833" in _sdb_sheet
          and ":pressed" in _sdb_sheet and "#0f1115" in _sdb_sheet
          and ":focus" in _sdb_sheet,
          "SteamDB badge has no outline in any state; hover/pressed/focus feedback preserved")
    check(all("border: 1px solid" not in w.styleSheet() and "border: none" in w.styleSheet()
              for w in (dlg.size_val_lbl, dlg.build_val_lbl, dlg.date_val_lbl)),
          "hero snippets have no outline")
    _build_text, _build_sheet = dlg.build_val_lbl.text(), dlg.build_val_lbl.styleSheet()
    _status_text = dlg._status_lbl.text()
    hero_mod.set_build_snippet(dlg, "424242", "update", "Installed build 424242")
    check("#ffb74d" in dlg.build_val_lbl.styleSheet().lower()
          and "border: 1px solid" not in dlg.build_val_lbl.styleSheet(),
          "update snippet keeps orange feedback with no outline")
    dlg.build_val_lbl.setText(_build_text)
    dlg.build_val_lbl.setStyleSheet(_build_sheet)
    dlg._status_lbl.setText(_status_text)

    import core.ratings as ratings_mod

    _orig_tier, _orig_denuvo = ratings_mod.get_protondb_tier, ratings_mod.get_denuvo_status
    try:
        ratings_mod.get_protondb_tier = lambda appid: "platinum"
        ratings_mod.get_denuvo_status = lambda appid: "cracked"
        hero_mod.update_title(dlg)
        _p_sheet = dlg._proton_badge_lbl.styleSheet()
        check("border: 1px solid" not in _p_sheet and "border: none" in _p_sheet
              and ":hover" in _p_sheet and "#b0bec5" in _p_sheet.lower()
              and ":pressed" in _p_sheet and ":focus" in _p_sheet,
              "ProtonDB badge has no outline in any state; hover/pressed/focus feedback preserved")
        _d_sheet = dlg._denuvo_badge_lbl.styleSheet()
        check("border: 1px solid" not in _d_sheet and "border: none" in _d_sheet
              and "#81c784" in _d_sheet.lower(),
              "Denuvo badge has no outline; status colour feedback preserved")
        ratings_mod.get_protondb_tier = lambda appid: None
        ratings_mod.get_denuvo_status = lambda appid: None
        hero_mod.update_title(dlg)
        _p_sheet = dlg._proton_badge_lbl.styleSheet()
        check("border: 1px solid" not in _p_sheet and ":hover" in _p_sheet
              and "#4b5563" in _p_sheet.lower() and ":pressed" in _p_sheet
              and ":focus" in _p_sheet,
              "ProtonDB fetching badge has no outline in any state; feedback preserved")
    finally:
        ratings_mod.get_protondb_tier = _orig_tier
        ratings_mod.get_denuvo_status = _orig_denuvo
        hero_mod.update_title(dlg)

    # ------------------------------------------------------------------
    print("=== populated Info: wide cover, title actions, aside, grouped rows ===")
    pump_until(app, lambda: dlg.validate_btn.text() != "Fetching...", timeout=5.0)
    pump_for(app, 0.2)
    capture_details_screenshot(dlg, "info")

    def _anc_is(widget, ancestor):
        w = widget
        while w is not None:
            if w is ancestor:
                return True
            w = w.parentWidget()
        return False

    from PyQt6.QtCore import QPoint

    def _pos(widget):
        p = widget.mapTo(dlg, QPoint(0, 0))
        return p.x(), p.y()

    check(dlg.hero.width() >= 700 and dlg.hero.height() >= 140,
          "wide cover spans the window at the default 800px width")
    check(widget_visibly_sized(dlg.name_lbl)
          and "Spacewar Lazy Fixture" in dlg.name_lbl.text(),
          "big game title visible in the title row")
    check(dlg._status_lbl.text().startswith("Up to date")
          and ("MB" in dlg._status_lbl.text() or "MiB" in dlg._status_lbl.text()),
          f"status line shows real update state and size (got {dlg._status_lbl.text()!r})")
    check(widget_visibly_sized(dlg.folder_tile) and widget_visibly_sized(dlg.validate_btn)
          and _anc_is(dlg.folder_tile, dlg._info_aside)
          and not _anc_is(dlg.folder_tile, dlg._title_bar_widget)
          and _anc_is(dlg.validate_btn, dlg._title_bar_widget)
          and _pos(dlg.folder_tile)[0] >= _pos(dlg._info_aside)[0],
          "existing Open folder is a full-width aside action; Verify remains in the title row")
    check(dlg.branch_combo.isHidden() and dlg.branch_combo.count() <= 1
          and widget_visibly_sized(dlg.folder_tile),
          "branch selector hidden at <=1 choice initially; Open folder stays accessible")
    check(widget_visibly_sized(dlg._info_aside)
          and _pos(dlg._info_aside)[0] > _pos(dlg.update_all_tile)[0]
          and dlg._info_aside.width() >= 230,
          "rounded aside sits right of the main column at desktop width")
    check(widget_visibly_sized(dlg.folder_tile)
          and _pos(dlg.folder_tile)[0] >= _pos(dlg._info_aside)[0]
          and widget_visibly_sized(dlg._steamdb_btn)
          and dlg._steamdb_btn.text() == "SteamDB"
          and _anc_is(dlg._steamdb_btn, dlg._info_aside)
          and widget_visibly_sized(dlg.uninstall_tile)
          and _anc_is(dlg.uninstall_tile, dlg._info_aside),
          "aside holds Open folder, SteamDB button and Uninstall (branch slot above folder)")
    check(dlg.update_all_tile.width() > 300 and dlg.pin_tile.width() > 300
          and widget_visibly_sized(dlg.update_all_tile)
          and widget_visibly_sized(dlg.pin_tile),
          "Updates settings are full-width grouped rows")
    check(dlg.pin_tile.title_lbl.text() == "Keep custom build",
          "pin tile label is exactly 'Keep custom build'")
    check(widget_visibly_sized(dlg.sls_tile) and dlg.sls_tile.width() > 300,
          "Online settings are full-width grouped rows")
    _sls_was_enabled = dlg.sls_tile.isEnabled()
    dlg.sls_tile.setEnabled(True)  # fixture AppID 480 starts disabled; enable to take focus
    dlg.sls_tile.setFocus()
    app.processEvents()
    check(dlg.sls_tile.hasFocus()
          and dlg.sls_tile.focusPolicy() != Qt.FocusPolicy.NoFocus
          and ":focus" in dlg.sls_tile.styleSheet()
          and "border-bottom" not in dlg.sls_tile.styleSheet(),
          "SLSonline row_mode focus: keyboard focus kept, no stray bottom underline")
    check(all("border-bottom" not in t.styleSheet() and ":focus" in t.styleSheet()
              for t in (dlg.pin_tile, dlg.update_all_tile)),
          "other row_mode tiles: focus rule has no bottom underline")
    dlg.sls_tile.clearFocus()
    dlg.sls_tile.setEnabled(_sls_was_enabled)
    app.processEvents()
    _headings = {w.text() for w in dlg.findChildren(QLabel) if w.text() in ("Updates", "Online")}
    check(_headings == {"Online"}, "only the flat Online section heading remains (Updates header removed)")
    check(sum(1 for b in dlg.findChildren(QPushButton) if b.text() and b.text() == dlg.validate_btn.text()) == 1
          and sum(1 for b in dlg.findChildren(QPushButton) if b.text() == "SteamDB") == 1,
          "title/aside actions are the existing widgets, not duplicates")

    print("=== compact width: aside stacks below the main column ===")
    dlg.resize(620, dlg.height())
    pump_for(app, 0.3)
    capture_details_screenshot(dlg, "info_compact")
    check(dlg._info_aside.isVisible()
          and _pos(dlg._info_aside)[1] > _pos(dlg.update_all_tile)[1]
          and widget_visibly_sized(dlg._info_aside),
          "aside moves below the main column at compact width")
    dlg.resize(800, dlg.height())
    pump_for(app, 0.3)
    check(_pos(dlg._info_aside)[0] > _pos(dlg.update_all_tile)[0]
          and _pos(dlg._info_aside)[1] <= _pos(dlg.update_all_tile)[1],
          "aside returns beside the main column at desktop width")
    check(getattr(dlg, "_game_tier", None) == "managed"
          and "ASSella" in dlg._managed_by_lbl.text()
          and dlg.branch_combo.isHidden() and dlg.branch_combo.count() <= 1
          and not dlg.validate_btn.isHidden()
          and widget_visibly_sized(dlg.folder_tile),
          "main fixture is ASSella-managed: Verify offered, single-choice branch hidden, folder accessible")
    check(dlg._tab_buttons[0].text() == "Overview" and "Builds" in label_idx
          and not any(b.text() == "Launch" for b in dlg.findChildren(QPushButton)),
          "first tab renamed Overview (Builds kept), and no Launch button anywhere")
    check(widget_visibly_sized(dlg.check_updates_btn)
          and dlg.check_updates_btn.text() == "Check for Updates"
          and dlg.check_updates_btn.isEnabled()
          and _anc_is(dlg.check_updates_btn, dlg._title_bar_widget)
          and not _anc_is(dlg.check_updates_btn, dlg._info_aside)
          and dlg._title_actions_layout.indexOf(dlg.check_updates_btn)
          == dlg._title_actions_layout.indexOf(dlg.validate_btn) - 1
          and _pos(dlg.check_updates_btn)[0] < _pos(dlg.validate_btn)[0]
          and dlg.check_updates_btn.height() == dlg.validate_btn.height() == 36
          and dlg.check_updates_btn.minimumWidth() == dlg.validate_btn.minimumWidth(),
          "Check for Updates sits immediately left of Verify in the title row "
          "(matched height/min-width), no longer in the aside")
    check(dlg._install_status_lbl.text() == "Up to date"
          and dlg._installed_build_lbl.text() == "999999999"
          and dlg._installed_branch_lbl.text() == "public"
          and dlg._latest_build_lbl.text().split(" ")[0] in ("123456", "999999999"),
          f"aside Details show status/installed/latest/branch "
          f"(status={dlg._install_status_lbl.text()!r} installed={dlg._installed_build_lbl.text()!r} "
          f"latest={dlg._latest_build_lbl.text()!r} branch={dlg._installed_branch_lbl.text()!r})")
    # Patch estimate rides on the Latest build row only while an update is pending.
    from ui.dialogs.game_details.info_tab import refresh_details_aside as _refresh_aside
    _est = 1536 * 1024 * 1024
    _prev_status = dlg.game_data.get("update_status")
    dlg.game_data["update_status"] = "update_available"
    dlg.game_data["update_size_estimate"] = _est
    _refresh_aside(dlg)
    check("~1.50 GiB patch" in dlg._latest_build_lbl.text()
          and dlg._latest_build_lbl.text().split(" ")[0] in ("123456", "999999999"),
          f"pending update shows patch estimate on Latest build "
          f"(latest={dlg._latest_build_lbl.text()!r})")
    dlg.game_data.pop("update_size_estimate", None)
    _refresh_aside(dlg)
    check("patch" not in dlg._latest_build_lbl.text(),
          f"estimate hides when absent (latest={dlg._latest_build_lbl.text()!r})")
    dlg.game_data["update_status"] = _prev_status
    _refresh_aside(dlg)
    check(dlg._platform_lbl.text() == "Unknown",
          "platform is Unknown without installed depot data (never guessed from the host OS)")

    # ------------------------------------------------------------------
    print("=== titlebar overlay on art + collapsing cover + SteamDB column ===")
    from PyQt6.QtCore import QEvent, QPointF, QRect
    from PyQt6.QtGui import QMouseEvent, QWheelEvent

    dlg.resize(800, 560)
    dlg._switch_tab(0)
    pump_for(app, 0.3)
    sb = dlg.uninstall_scroll.verticalScrollBar()
    check(sb.value() == 0 and dlg.hero.height() >= 140,
          f"cover starts full height at scroll top (hero={dlg.hero.height()})")
    bar = dlg.title_bar
    check(dlg.layout().indexOf(bar) == -1 and bar.parentWidget() is dlg,
          "no separate title strip: titlebar is not in the root layout (overlay)")
    check(dlg.windowTitle() == "Spacewar Lazy Fixture — Details"
          and bar.title_label.text() == dlg.windowTitle()
          and not bar.title_label.isVisible(),
          "native window title retained; strip label text kept but not shown")
    check(bar.isVisible() and widget_visibly_sized(bar.maximize_btn)
          and widget_visibly_sized(bar.close_btn)
          and bar.x() + bar.width() <= dlg.width()
          and bar.y() < dlg.hero.height()
          and bar.y() + bar.height() <= dlg.hero.height(),
          "maximize/close overlay the hero's top-right art")

    # Badge clearance: visible badges must not sit under the overlay, must
    # keep one constant full height, and Denuvo sits directly left of ProtonDB.
    _full_badge_h = None
    try:
        ratings_mod.get_protondb_tier = lambda appid: "platinum"
        ratings_mod.get_denuvo_status = lambda appid: "cracked"
        hero_mod.update_title(dlg)
        app.processEvents()
        _bp = dlg._proton_badge_lbl.mapTo(dlg, QPoint())
        _badge_rect = QRect(_bp.x(), _bp.y(), dlg._proton_badge_lbl.width(),
                            dlg._proton_badge_lbl.height())
        _maxp = bar.maximize_btn.mapTo(dlg, QPoint())
        _max_rect = QRect(_maxp.x(), _maxp.y(), bar.maximize_btn.width(), bar.maximize_btn.height())
        _closep = bar.close_btn.mapTo(dlg, QPoint())
        _close_rect = QRect(_closep.x(), _closep.y(), bar.close_btn.width(), bar.close_btn.height())
        check(dlg._proton_badge_lbl.isVisible()
              and not _badge_rect.intersects(bar.geometry())
              and not _badge_rect.intersects(_max_rect)
              and not _badge_rect.intersects(_close_rect),
              "ProtonDB badge clears the overlay window controls")
        _dp = dlg._denuvo_badge_lbl.mapTo(dlg, QPoint())
        _full_badge_h = dlg._proton_badge_lbl.height()
        check(dlg._denuvo_badge_lbl.isVisible()
              and dlg._denuvo_badge_lbl.height() == _full_badge_h > 0
              and _full_badge_h == hero_mod._protondb_badge_size().height(),
              "Denuvo/ProtonDB badges share one constant full height at full cover")
        _gap = _bp.x() - (_dp.x() + dlg._denuvo_badge_lbl.width())
        check(_dp.y() == _bp.y()
              and abs((_dp.y() + dlg._denuvo_badge_lbl.height() / 2)
                      - (bar.y() + bar.height() / 2)) <= 1
              and 0 <= _gap <= 16,
              f"Denuvo directly left of ProtonDB, row centred on overlay bar (gap={_gap})")
        _bo = getattr(dlg, "_badge_overlay", None)
        check(_bo is not None and _bo.parentWidget() is dlg
              and _anc_is(dlg._proton_badge_lbl, _bo)
              and _anc_is(dlg._denuvo_badge_lbl, _bo)
              and not _anc_is(dlg._proton_badge_lbl, dlg.hero)
              and _bo.isVisible()
              and _bo.x() + _bo.width() <= bar.x(),
              "badges live on a dialog-level overlay left of the window controls, not in the hero")
        capture_details_screenshot(dlg, "info_badges")
    finally:
        ratings_mod.get_protondb_tier = lambda appid: None
        ratings_mod.get_denuvo_status = lambda appid: None
        hero_mod.update_title(dlg)
        app.processEvents()

    bar.update_style()
    bar.update_accent_color(QColor("#a1c9fd"))
    app.processEvents()
    check("#gameDetailsOverlayBar" in bar.styleSheet()
          and "border:" not in bar.styleSheet()
          and bar.__class__.__name__ == "DialogTitleBar"
          and "update_style" not in bar.__dict__
          and "update_accent_color" not in bar.__dict__
          and bar.parentWidget() is dlg and bar.isVisible(),
          "overlay panel styling survives titlebar theme rebuild (subclass, no wrappers)")
    from ui.dialogs.game_details.window_style import position_badge_overlay

    dlg._proton_badge_lbl.hide()
    dlg._denuvo_badge_lbl.hide()
    position_badge_overlay(dlg)
    app.processEvents()
    check(not dlg._badge_overlay.isVisible(),
          "badge overlay hides when no badge shows")
    hero_mod.update_title(dlg)
    app.processEvents()
    hero_mod.apply_classic_header(dlg)
    pump_for(app, 0.2)
    check(bar.parentWidget() is dlg and bar.isVisible()
          and widget_visibly_sized(bar.close_btn)
          and bar.y() + bar.height() <= dlg.hero.height()
          and dlg.hero.height() >= 140,
          "overlay survives cover/logo rebuild, cover still full at scroll top")

    def _send_mouse(widget, etype, local_xy, global_xy, buttons):
        app.sendEvent(widget, QMouseEvent(
            etype, QPointF(*local_xy), QPointF(*global_xy),
            Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier))

    _start = dlg.pos()
    _send_mouse(dlg.hero, QEvent.Type.MouseButtonPress, (300, 80),
                (dlg.mapToGlobal(QPoint(300, 80)).x(), dlg.mapToGlobal(QPoint(300, 80)).y()),
                Qt.MouseButton.LeftButton)
    _send_mouse(dlg.hero, QEvent.Type.MouseMove, (330, 85),
                (_start.x() + 330, _start.y() + 85),
                Qt.MouseButton.LeftButton)
    app.processEvents()
    check(dlg.pos() != _start, "dragging empty hero art moves the window")

    _was_max = dlg.isMaximized()
    _send_mouse(dlg.hero, QEvent.Type.MouseButtonDblClick, (300, 80),
                (dlg.mapToGlobal(QPoint(300, 80)).x(), dlg.mapToGlobal(QPoint(300, 80)).y()),
                Qt.MouseButton.LeftButton)
    pump_for(app, 0.2)
    check(dlg.isMaximized() != _was_max, "double-clicking hero art toggles maximize")
    _send_mouse(dlg.hero, QEvent.Type.MouseButtonDblClick, (300, 80),
                (dlg.mapToGlobal(QPoint(300, 80)).x(), dlg.mapToGlobal(QPoint(300, 80)).y()),
                Qt.MouseButton.LeftButton)
    pump_for(app, 0.2)
    check(dlg.isMaximized() == _was_max, "second double-click restores the window")
    _send_mouse(bar, QEvent.Type.MouseButtonDblClick, (4, 16),
                (bar.mapToGlobal(QPoint(4, 16)).x(), bar.mapToGlobal(QPoint(4, 16)).y()),
                Qt.MouseButton.LeftButton)
    pump_for(app, 0.2)
    check(dlg.isMaximized() != _was_max, "double-clicking the overlay bar toggles maximize")
    _send_mouse(bar, QEvent.Type.MouseButtonDblClick, (4, 16),
                (bar.mapToGlobal(QPoint(4, 16)).x(), bar.mapToGlobal(QPoint(4, 16)).y()),
                Qt.MouseButton.LeftButton)
    pump_for(app, 0.2)
    check(dlg.isMaximized() == _was_max, "second overlay double-click restores the window")

    dlg.resize(800, 560)
    pump_for(app, 0.3)
    if sb.value():
        sb.setValue(0)
        pump_until(app, lambda: dlg.hero.height() >= 140, timeout=3.0)
    _size0 = (dlg.width(), dlg.height())
    _full_h = dlg.hero.height()
    check(sb.maximum() > 0 and _full_h >= 140 and _size0 == (800, 560),
          f"real Info scrollbar can scroll at 800x560 (max={sb.maximum()}, hero={_full_h})")
    # Badges visible + a long title for the collapse checks below.
    _full_badge_h = _full_badge_h or hero_mod._protondb_badge_size().height()
    _orig_name_text = dlg.name_lbl.text()
    check("font-size: 20pt" in dlg.name_lbl.styleSheet(),
          "game title at full size before scrolling")
    ratings_mod.get_protondb_tier = lambda appid: "platinum"
    ratings_mod.get_denuvo_status = lambda appid: "cracked"
    hero_mod.update_title(dlg)
    _long_title = (
        "A Very Long Game Title That Keeps Going And Going "
        "With Director's Cut Ultimate Edition Plus More Words"
    )
    dlg.name_lbl.setText(_long_title)
    app.processEvents()
    check(dlg._proton_badge_lbl.height() == _full_badge_h
          and dlg._denuvo_badge_lbl.height() == _full_badge_h,
          "badges at constant full height before collapse (long title present)")
    sb.setValue(sb.maximum())
    _collapsed_ok = pump_until(app, lambda: dlg.hero.height() <= 44, timeout=3.0)
    pump_for(app, 0.35)
    _h_settled = dlg.hero.height()
    pump_for(app, 0.25)
    check(_collapsed_ok and dlg.hero.height() <= 44
          and abs(dlg.hero.height() - _h_settled) <= 1,
          f"scrolling Info down collapses the cover and settles (hero={dlg.hero.height()})")
    check((dlg.width(), dlg.height()) == _size0,
          "dialog size unchanged while the cover collapses")
    check(bar.isVisible() and widget_visibly_sized(bar.maximize_btn)
          and widget_visibly_sized(bar.close_btn)
          and bar.y() + bar.height() <= dlg.hero.height() + 2
          and widget_visibly_sized(dlg.folder_tile)
          and widget_visibly_sized(dlg.validate_btn)
          and widget_visibly_sized(dlg.name_lbl),
          "window controls, Verify and game title stay visible when collapsed")
    check(dlg._denuvo_badge_lbl.height() == _full_badge_h
          and dlg._proton_badge_lbl.height() == _full_badge_h
          and dlg._proton_badge_lbl.isVisible() and dlg._denuvo_badge_lbl.isVisible(),
          f"badges keep constant full height at 40px collapse (denuvo={dlg._denuvo_badge_lbl.height()}, "
          f"proton={dlg._proton_badge_lbl.height()}, full={_full_badge_h})")
    _name_pos = dlg.name_lbl.mapTo(dlg, QPoint(0, 0))
    _title_pos = dlg._title_bar_widget.mapTo(dlg, QPoint(0, 0))
    check("font-size: 16pt" in dlg.name_lbl.styleSheet()
          and "A Very Long Game Title" in dlg.name_lbl.text(),
          "long game title slightly smaller while scrolled/collapsed")
    check(not dlg.name_lbl.wordWrap()
          and dlg.name_lbl.text() != _long_title
          and dlg.name_lbl.text().endswith("…")
          and dlg.name_lbl.toolTip() == _long_title
          and dlg.name_lbl.accessibleName() == _long_title,
          "collapsed long title is one right-elided line; full title kept as tooltip/accessible name")
    check(dlg.name_lbl.height() < 48
          and _name_pos.y() >= _title_pos.y()
          and _name_pos.y() + dlg.name_lbl.height()
          <= _title_pos.y() + dlg._title_bar_widget.height(),
          f"collapsed title actually inside the title row contents (h={dlg.name_lbl.height()}, "
          f"y={_name_pos.y()}, title_y={_title_pos.y()}, title_h={dlg._title_bar_widget.height()})")
    # A logo landing while collapsed rebuilds the cover layout: badges must
    # not be squeezed by the logo row/margins, and the cover stays collapsed.
    from PyQt6.QtGui import QPixmap as _QPixmap

    _logo_px = _QPixmap(400, 100)
    _logo_px.fill(QColor("#336699"))
    hero_mod.apply_logo_header(dlg, _logo_px)
    pump_for(app, 0.2)
    _dp2 = dlg._denuvo_badge_lbl.mapTo(dlg, QPoint(0, 0))
    _pp2 = dlg._proton_badge_lbl.mapTo(dlg, QPoint(0, 0))
    _gap2 = _pp2.x() - (_dp2.x() + dlg._denuvo_badge_lbl.width())
    check(dlg.hero.height() <= 44 and dlg._has_title_logo
          and dlg._denuvo_badge_lbl.height() == _full_badge_h
          and dlg._proton_badge_lbl.height() == _full_badge_h
          and _dp2.y() == _pp2.y()
          and abs((_dp2.y() + dlg._denuvo_badge_lbl.height() / 2)
                  - (bar.y() + bar.height() / 2)) <= 1
          and 0 <= _gap2 <= 16
          and "font-size: 16pt" in dlg.name_lbl.styleSheet()
          and not dlg.name_lbl.wordWrap() and dlg.name_lbl.text().endswith("…")
          and dlg.name_lbl.toolTip() == _long_title and dlg.name_lbl.height() < 48,
          f"logo rebuild while collapsed: badges full height/cluster, cover stays slim (gap={_gap2})")
    capture_details_screenshot(dlg, "info_collapsed_badges_logo")
    hero_mod.apply_classic_header(dlg)
    pump_for(app, 0.2)
    check(dlg.hero.height() <= 44
          and dlg._proton_badge_lbl.height() == _full_badge_h
          and dlg._denuvo_badge_lbl.height() == _full_badge_h
          and not dlg.name_lbl.wordWrap() and dlg.name_lbl.text().endswith("…")
          and dlg.name_lbl.height() < 48,
          "classic rebuild while collapsed also keeps badge full height and elided single-line title")
    capture_details_screenshot(dlg, "info_collapsed_800x560")

    if sb.value() == 0:  # Already clamped: setValue(0) alone cannot emit a scroll.
        _vp = dlg.uninstall_scroll.viewport()
        app.sendEvent(_vp, QWheelEvent(QPointF(100, 100), _vp.mapToGlobal(QPointF(100, 100)),
            QPoint(0, 0), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, False))
    sb.setValue(0)
    check(pump_until(app, lambda: dlg.hero.height() >= 140, timeout=3.0),
          "scrolling back to the top restores the full cover")
    check("font-size: 20pt" in dlg.name_lbl.styleSheet(),
          "game title restored to full size at scroll top")
    check(dlg.name_lbl.wordWrap() and dlg.name_lbl.text() == _long_title
          and dlg.name_lbl.toolTip() != _long_title,
          "expanded long title restored in full (wrap on, elision tooltip cleared)")
    ratings_mod.get_protondb_tier = lambda appid: None
    ratings_mod.get_denuvo_status = lambda appid: None
    hero_mod.update_title(dlg)  # restores the real name text and badge states
    app.processEvents()
    dlg._switch_tab(0)
    dlg._switch_tab(0)
    sb.setValue(60)
    pump_for(app, 0.4)
    check(44 < dlg.hero.height() < _full_h - 20,
          f"partial scroll partially collapses the cover (hero={dlg.hero.height()})")
    # The aside's Details rows + Check for Updates button make the Info
    # content taller (inner 410 -> 632 vs HEAD), so partial collapse no
    # longer reaches the bottom of the shrunk range by itself -- the
    # cover still shrinks 1:1 with scroll (60px -> hero 150 -> 90), it
    # just sits inside a taller range. Assert the clamp directly:
    # requesting beyond the shrunk maximum clamps to it (and fully
    # collapses), then restore the partial state so the wheel-down tick
    # below remains the genuine "scroll further" signal.
    _shrunk_max = sb.maximum()
    check(sb.value() < _shrunk_max,
          f"partial scroll sits above the bottom of the taller shrunk range "
          f"(value={sb.value()}, max={_shrunk_max}, hero={dlg.hero.height()})")
    sb.setValue(_shrunk_max + 1000)
    pump_until(app, lambda: dlg.hero.height() <= 44, timeout=3.0)
    pump_for(app, 0.1)
    check(sb.value() == sb.maximum() and dlg.hero.height() <= 44,
          f"value beyond shrunk maximum clamps to the bottom "
          f"(value={sb.value()}, max={sb.maximum()}, hero={dlg.hero.height()})")
    sb.setValue(60)
    pump_for(app, 0.4)
    check(44 < dlg.hero.height() < _full_h - 20,
          f"partial collapse restored at scroll 60 (hero={dlg.hero.height()})")
    _vp = dlg.uninstall_scroll.viewport()
    _vg = _vp.mapToGlobal(QPoint(100, 100))
    app.sendEvent(_vp, QWheelEvent(
        QPointF(100, 100), QPointF(_vg.x(), _vg.y()),
        QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False))
    pump_for(app, 0.4)
    check(dlg.hero.height() <= 44, "wheel-down from partial collapse after tab re-selection fully collapses (no duplicate binding)")
    if sb.value() == 0:
        # Range clamped to 0/0 at full collapse: setValue(0) would be a no-op,
        # so restore the way a user does -- a wheel-up tick on the viewport.
        _vg2 = _vp.mapToGlobal(QPoint(100, 100))
        app.sendEvent(_vp, QWheelEvent(
            QPointF(100, 100), QPointF(_vg2.x(), _vg2.y()),
            QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False))
    else:
        sb.setValue(0)
    pump_until(app, lambda: dlg.hero.height() >= 140, timeout=3.0)
    pump_for(app, 0.2)
    check(dlg.hero.height() >= 140 and (dlg.width(), dlg.height()) == _size0,
          f"cover restored at top, dialog size still unchanged (hero={dlg.hero.height()}, "
          f"size={(dlg.width(), dlg.height())}, expected={_size0}, sb={sb.value()}/{sb.maximum()})")

    _aside_btns = [dlg.folder_tile, dlg._steamdb_btn, dlg.move_to_vapor_btn, dlg.uninstall_tile]
    check(dlg._steamdb_btn.text() == "SteamDB"
          and dlg._steamdb_btn.icon().isNull()
          and sum(1 for b in dlg.findChildren(QPushButton) if b.text() == "SteamDB") == 1,
          "SteamDB label is exactly 'SteamDB' once, with no wordmark icon")
    check(len({b.height() for b in _aside_btns}) == 1
          and len({b.width() for b in _aside_btns}) == 1
          and all(b.width() > 0 for b in _aside_btns),
          "folder/SteamDB/move/uninstall share one actual height and width "
          f"(h={[b.height() for b in _aside_btns]}, w={[b.width() for b in _aside_btns]})")

    print("=== async branches: selector appears >1 choice, hides again at 1 ===")
    dlg.branches_loaded.emit({"public": {"buildid": "111"}, "beta": {"buildid": "222"}})
    pump_for(app, 0.2)
    check(dlg.branch_combo.count() == 2 and dlg.branch_combo.isVisible()
          and widget_visibly_sized(dlg.branch_combo)
          and _pos(dlg.folder_tile)[1] > _pos(dlg.branch_combo)[1]
          and _pos(dlg.folder_tile)[0] >= _pos(dlg._info_aside)[0],
          "async refresh with 2 choices shows branch selector, folder directly below it")
    _aside_btns2 = [dlg.branch_combo] + _aside_btns
    check(len({b.height() for b in _aside_btns2}) == 1
          and len({b.width() for b in _aside_btns2}) == 1
          and all(b.width() > 0 for b in _aside_btns2),
          "branch/folder/SteamDB/move/uninstall share one actual height and width when branch shown "
          f"(h={[b.height() for b in _aside_btns2]}, w={[b.width() for b in _aside_btns2]})")
    # Back to a single real choice (current selection is public): whole
    # selector hides again, folder/Verify stay accessible.
    dlg.settings.setValue(f"selected_branch/{dlg.appid}", "public")
    dlg.settings.setValue(f"installed_branch/{dlg.appid}", "public")
    dlg.branches_loaded.emit({"public": {"buildid": "111"}})
    pump_for(app, 0.2)
    check(dlg.branch_combo.count() <= 1 and dlg.branch_combo.isHidden()
          and widget_visibly_sized(dlg.folder_tile)
          and not dlg.validate_btn.isHidden(),
          "async refresh back to 1 choice hides whole branch selector; folder/Verify accessible")

    # Operation is explicit, never derived from button wording: relabel the
    # button as a verify action -- the recorded refresh operation must run.
    pump_for(app, 0.2)
    check(dlg.validate_btn.text() == "Refresh Manifests"
          and getattr(dlg._validate_operation, "value", None) == "refresh_manifests",
          f"fixture operation is Refresh Manifests (got text={dlg.validate_btn.text()!r} "
          f"op={getattr(dlg, '_validate_operation', None)!r})")
    _fetch_n = len(parent.fetch_calls)
    dlg.validate_btn.setText("Verify && Repair")  # misleading wording on purpose
    dlg.validate_btn.click()
    pump_for(app, 0.2)
    _args, _kwargs = parent.fetch_calls[-1] if len(parent.fetch_calls) > _fetch_n else ((), {})
    check(len(parent.fetch_calls) > _fetch_n
          and _kwargs.get("download_only") is True
          and "is_verify" not in _kwargs
          and not (isinstance(_args[0], dict) and _args[0].get("_is_verify")),
          "click follows the recorded operation, not the button text (download-only refresh)")
    dlg.validate_btn.set_loading(False)
    dlg._update_validate_button()
    pump_for(app, 0.1)
    check(dlg.validate_btn.text() == "Refresh Manifests",
          "validate button label restored from the operation after the click")

    # ------------------------------------------------------------------
    print("=== header button shape, spinner gating, stuck-button failsafe ===")
    import re as _re_hdr
    import types as _types_hdr

    def _hdr_radii(sheet):
        return _re_hdr.findall(r"border-radius:\s*(\d+)px", sheet or "")

    def _hdr_disabled_radius_8(sheet):
        m = _re_hdr.search(r"QPushButton:disabled\s*\{([^}]*)\}", sheet or "")
        return bool(m and "border-radius: 8px" in m.group(1))

    check(dlg.check_updates_btn.height() == dlg.validate_btn.height() == 36
          and dlg.check_updates_btn.minimumWidth() == dlg.validate_btn.minimumWidth() == 150
          and len(_hdr_radii(dlg.check_updates_btn.styleSheet())) >= 3
          and len(_hdr_radii(dlg.validate_btn.styleSheet())) >= 3
          and set(_hdr_radii(dlg.check_updates_btn.styleSheet())) == {"8"}
          and set(_hdr_radii(dlg.validate_btn.styleSheet())) == {"8"}
          and _hdr_disabled_radius_8(dlg.check_updates_btn.styleSheet())
          and _hdr_disabled_radius_8(dlg.validate_btn.styleSheet()),
          "title-row buttons share 36px/min-width 150 and 8px radius (normal/hover/disabled)")
    check(str(dlg.accent_color).lower() in dlg.validate_btn.styleSheet().lower()
          and str(dlg.accent_color).lower() not in dlg.check_updates_btn.styleSheet().lower(),
          "validate keeps accent fill while Check for Updates keeps neutral fill")

    def _white_px(img, x0, x1, y0, y1):
        return sum(1 for yy in range(max(0, y0), min(img.height(), y1))
                   for xx in range(max(0, x0), min(img.width(), x1))
                   if img.pixelColor(xx, yy).name().lower() == "#ffffff")

    dlg.validate_btn.set_loading(True)
    app.processEvents()
    _lbl_img = dlg.validate_btn.grab().toImage()
    _cy = _lbl_img.height() // 2
    check(_white_px(_lbl_img, 8, 32, _cy - 9, _cy + 10) == 0,
          "labeled loading button draws no spinner arc (clean text only)")
    dlg.validate_btn.set_loading(False)
    dlg._update_validate_button()
    from ui.progress_button import ProgressButton as _ProgressButton

    _compact_btn = _ProgressButton("", dlg)
    _compact_btn.setFixedSize(40, 36)
    _compact_btn.setStyleSheet("QPushButton { background-color: #111318; border: none; }")
    _compact_btn.show()
    _compact_btn.set_loading(True)
    app.processEvents()
    _cmp_img = _compact_btn.grab().toImage()
    _ccx, _ccy = _cmp_img.width() // 2, _cmp_img.height() // 2
    check(_cmp_img.width() > 0 and _white_px(_cmp_img, _ccx - 10, _ccx + 11, _ccy - 10, _ccy + 11) > 0,
          "compact/icon-only loading button keeps centred spinner")
    _compact_btn.set_loading(False)
    _compact_btn.close()
    _compact_btn.deleteLater()
    app.processEvents()

    parent._active_fetches = set()
    dlg.validate_btn.click()
    pump_for(app, 0.1)
    _failsafe_timer = getattr(dlg, "_stuck_header_failsafe_timer", None)
    check(getattr(dlg.validate_btn, "_is_loading", False) and not dlg.validate_btn.isEnabled()
          and _failsafe_timer is not None and _failsafe_timer.isSingleShot()
          and _failsafe_timer.interval() == 20000,
          "validate click arms one dialog-owned 20s single-shot failsafe")
    _failsafe_timer.timeout.emit()
    pump_for(app, 0.1)
    check(not getattr(dlg.validate_btn, "_is_loading", False) and dlg.validate_btn.isEnabled()
          and dlg.validate_btn.text() == "Refresh Manifests",
          "failsafe resets validate button when no fetch/job started (idle-stuck)")

    dlg.validate_btn.click()
    pump_for(app, 0.1)
    parent._active_fetches = {str(dlg.appid)}
    _failsafe_timer.timeout.emit()
    pump_for(app, 0.1)
    check(getattr(dlg.validate_btn, "_is_loading", False) and not dlg.validate_btn.isEnabled(),
          "failsafe does not reset validate while an active fetch for this AppID runs")
    parent._active_fetches = set()
    parent.task_manager = _types_hdr.SimpleNamespace(is_processing=True)
    _failsafe_timer.timeout.emit()
    pump_for(app, 0.1)
    check(getattr(dlg.validate_btn, "_is_loading", False) and not dlg.validate_btn.isEnabled(),
          "failsafe does not reset validate while task_manager is processing")
    del parent.task_manager
    _failsafe_timer.timeout.emit()
    pump_for(app, 0.1)
    check(not getattr(dlg.validate_btn, "_is_loading", False) and dlg.validate_btn.isEnabled(),
          "failsafe resets validate once fetch and processing have cleared")

    parent.game_manager = _types_hdr.SimpleNamespace(check_single_game_update=lambda aid: None)
    try:
        dlg.check_updates_btn.click()
        pump_for(app, 0.15)
        check(not dlg.check_updates_btn.isEnabled()
              and getattr(dlg, "_check_click_pending", False),
              "check click disables Check for Updates while checking (failsafe armed)")
        _failsafe_timer.timeout.emit()
        pump_for(app, 0.1)
        check(dlg.check_updates_btn.isEnabled()
              and not getattr(dlg, "_check_click_pending", False),
              "failsafe re-enables Check for Updates when idle-stuck (not vapor)")
        # A resolved status signal (not the 20s failsafe) clears the pending
        # check flag, stops the failsafe and re-enables the button.
        dlg.check_updates_btn.click()
        pump_for(app, 0.15)
        dlg._on_status_changed(dlg.appid, "up_to_date")
        pump_for(app, 0.1)
        check(dlg.check_updates_btn.isEnabled()
              and not getattr(dlg, "_check_click_pending", False)
              and dlg.check_updates_btn.toolTip() == "Check Steam for updates"
              and not _failsafe_timer.isActive(),
              "resolved status signal re-enables Check, restores tooltip, "
              "clears pending and stops the failsafe timer")
        # ...unless a validate click is still pending: the shared failsafe
        # timer must stay armed for that button.
        dlg.check_updates_btn.click()
        pump_for(app, 0.15)
        dlg._validate_click_pending = True
        dlg._on_status_changed(dlg.appid, "up_to_date")
        pump_for(app, 0.1)
        check(not getattr(dlg, "_check_click_pending", False)
              and _failsafe_timer.isActive(),
              "status signal keeps failsafe armed while a validate click is pending")
        from ui.dialogs.library.actions import LibraryActionsMixin
        dlg.validate_btn.set_loading(True)
        dlg.validate_btn.setText("Verifying...")
        owner = _types_hdr.SimpleNamespace(_active_fetches={str(dlg.appid)})
        LibraryActionsMixin._cancel_verify_fetch(owner, dlg.appid, dlg)
        check(not dlg._validate_click_pending and not owner._active_fetches
              and not dlg.validate_btn._is_loading and dlg.validate_btn.text() != "Verifying...",
              "completed audit refreshes the actual details button immediately")
        _failsafe_timer.stop()
    finally:
        try:
            del parent.game_manager
        except Exception:
            pass
        pump_for(app, 0.2)

    # ------------------------------------------------------------------
    print("=== restricted tier: Steam-managed presentation, actions stay gated ===")
    restricted_data = {k: v for k, v in game_data.items() if k != "source"}
    rdlg = g2.GameDetailsDialogV2(parent, dict(restricted_data))
    live.append(rdlg)
    rdlg.show()
    app.processEvents()
    pump_for(app, 0.3)
    check(getattr(rdlg, "_game_tier", None) == "catalog",
          "restricted fixture resolves to the catalog (Steam-owned) tier")
    check(rdlg.branch_combo.isHidden() and rdlg.validate_btn.isHidden(),
          "branch combo and Verify stay hidden for a Steam-managed install")
    check(any(w.text().startswith("Steam manages this installation")
              for w in rdlg.findChildren(QLabel)),
          "Steam-manages banner shown for the restricted install")
    check(rdlg._status_lbl.text().startswith("Managed by Steam"),
          f"status line agrees with the tier (got {rdlg._status_lbl.text()!r})")
    check(rdlg._managed_by_lbl.text() == "Steam",
          "Managed by reads Steam for the restricted install (no contradiction)")
    check(not rdlg.uninstall_tile.isEnabled()
          and not rdlg.move_to_vapor_btn.isEnabled()
          and not rdlg.remove_from_vapor_btn.isEnabled(),
          "uninstall/move stay disabled for the restricted install")
    check(widget_visibly_sized(rdlg.folder_tile)
          and _anc_is(rdlg.folder_tile, rdlg._info_aside),
          "Open folder stays accessible in the aside even with branch hidden (Steam-owned)")
    rdlg.branches_loaded.emit({"public": {"buildid": "111"}, "beta": {"buildid": "222"}})
    pump_for(app, 0.2)
    check(rdlg.branch_combo.count() == 2 and rdlg.branch_combo.isHidden()
          and rdlg.validate_btn.isHidden() and not rdlg.branch_combo.isEnabled(),
          "async >1 branches do not unhide branch/Verify for a Steam-owned install (ownership gate)")
    capture_details_screenshot(rdlg, "info_restricted")
    rdlg.close()
    pump_for(app, 0.2)

    # ------------------------------------------------------------------
    print("=== aside platform: from this game's installed depots only ===")
    platform_data = {
        **game_data,
        "installed_depots": {
            "230": {"config": {"os": "windows"}},
            "231": {"oslist": "macos"},
            "232": {},  # shared depot: platform comes from the game catalog
        },
        "depots": {
            "230": {"manifest": "1"},
            "232": {"oslist": "windows linux"},
        },
    }
    pdlg = g2.GameDetailsDialogV2(parent, dict(platform_data))
    live.append(pdlg)
    pdlg.show()
    app.processEvents()
    pump_for(app, 0.3)
    check(pdlg._platform_lbl.text() == "Windows, Linux, macOS",
          f"installed platform unions installed depot data incl. shared Win/Linux depot "
          f"(got {pdlg._platform_lbl.text()!r})")
    pdlg.close()
    pump_for(app, 0.2)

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
    check(dlg.choose_depots_btn.text() == "Manage Content…"
          and sum(1 for b in dlg.findChildren(QPushButton) if b.text() == "Reset Selection") == 1,
          "Tools depot actions keep Manage Content… / Reset Selection labels")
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

    dlg._switch_tab(builds_idx)
    pump_for(app, 0.3)
    check(getattr(dlg, "_cover_scroll_bar", None) is dlg.builds_scroll.verticalScrollBar(),
          "cover binds to the Builds page's own scrollbar while Builds is active")
    dlg._switch_tab(0)
    pump_for(app, 0.2)
    check(getattr(dlg, "_cover_scroll_bar", None) is dlg.uninstall_scroll.verticalScrollBar(),
          "cover rebinds to the Info scrollbar on return (single binding)")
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
    print("=== constructor extra tab: lazy, click-activated, reused, isolated ===")
    from ui.dialogs.game_details.tabs import DetailTab

    built_custom = []

    def _build_custom():
        counters["build_custom"] += 1
        page = QWidget()
        page.setObjectName("customExtraPage")
        built_custom.append(page)
        return page

    def _select_custom():
        counters["select_custom"] += 1

    cdlg = g2.GameDetailsDialogV2(
        parent, dict(game_data),
        extra_tabs=(DetailTab("custom", "Custom", _build_custom, _select_custom),))
    live.append(cdlg)
    cdlg.show()
    app.processEvents()
    pump_for(app, 0.2)

    cpages = dict(cdlg._pages_info)
    check(cpages.get("Custom") is not None
          and list(cpages)[-1] == "Custom",
          "custom tab supplied purely by constructor (no method names) is appended")
    cidx = cpages["Custom"]
    centry = cdlg._lazy_pages.get(cidx)
    check(centry is not None and centry["key"] == "custom" and not centry["built"]
          and counters["build_custom"] == 0 and not built_custom,
          "constructor extra tab is lazy: page not built at open")
    check(counters["select_custom"] == 0,
          "constructor extra tab on_select not run before selection")

    cdlg._tab_buttons[cidx].click()
    pump_for(app, 0.2)
    check(counters["build_custom"] == 1 and len(built_custom) == 1
          and centry["built"] and cdlg.stacked.currentIndex() == cidx,
          "real click on the extra tab builds it once and activates it")
    check(counters["select_custom"] == 1,
          "extra tab on_select runs once on activation")
    check(widget_visibly_sized(built_custom[0]),
          "extra tab page visible after click activation")

    cdlg._tab_buttons[cpages["Overview"]].click()
    pump_for(app, 0.1)
    cdlg._tab_buttons[cidx].click()
    pump_for(app, 0.1)
    check(counters["build_custom"] == 1 and len(built_custom) == 1
          and centry["built"] and cdlg.stacked.currentIndex() == cidx,
          "revisiting the extra tab reuses the built page (no rebuild)")
    check(counters["select_custom"] == 2,
          "extra tab on_select runs per successful selection")
    cdlg.close()
    pump_for(app, 0.2)

    check("Custom" not in [lbl for lbl, _i in dlg._pages_info],
          "extra tab does not leak into a dialog constructed without it")

    # ------------------------------------------------------------------
    print("=== constructor extra tab: failed first build retries ===")
    flaky_attempts = []
    flaky_pages = []

    def _flaky_build():
        flaky_attempts.append(1)
        if len(flaky_attempts) == 1:
            raise RuntimeError("synthetic extra-tab build failure")
        page = QWidget()
        page.setObjectName("flakyExtraPage")
        flaky_pages.append(page)
        return page

    def _flaky_select():
        counters["select_flaky"] += 1

    fdlg = g2.GameDetailsDialogV2(
        parent, dict(game_data),
        extra_tabs=(DetailTab("flaky", "Flaky", _flaky_build, _flaky_select),))
    live.append(fdlg)
    fdlg.show()
    app.processEvents()
    pump_for(app, 0.2)
    fpages = dict(fdlg._pages_info)
    fidx = fpages["Flaky"]
    fentry = fdlg._lazy_pages[fidx]
    fcount = fdlg.stacked.count()
    flogger = logging.getLogger("ui.dialogs.gamelibrary_v2")
    _old = flogger.level
    flogger.setLevel(logging.CRITICAL)
    try:
        fdlg._tab_buttons[fidx].click()
        pump_for(app, 0.2)
    finally:
        flogger.setLevel(_old)
    check(len(flaky_attempts) == 1 and not fentry["built"]
          and not flaky_pages and fdlg.stacked.count() == fcount,
          "failed first build of the extra tab leaves it unbuilt and the stack intact")
    check(fdlg.stacked.currentIndex() != fidx
          and not fdlg._tab_buttons[fidx].isChecked()
          and counters["select_flaky"] == 0,
          "failed flaky click does not switch to, check, or activate the tab")
    fdlg._tab_buttons[fidx].click()
    pump_for(app, 0.2)
    check(len(flaky_attempts) == 2 and fentry["built"]
          and len(flaky_pages) == 1 and fdlg.stacked.count() == fcount,
          "extra tab retries cleanly on the next click (stable stack, one page)")
    check(fdlg.stacked.currentIndex() == fidx
          and fdlg._tab_buttons[fidx].isChecked()
          and counters["select_flaky"] == 1,
          "second flaky click switches to, checks, and activates the tab exactly once")
    fdlg.close()
    pump_for(app, 0.2)

    # ------------------------------------------------------------------
    print("=== gated Depots tab: _init_depots_tab returns build_depots_panel(self) ===")
    import ui.dialogs.game_details.depots_tab as depots_mod

    depots_panels = []

    def _fake_depots_panel(dialog_arg):
        counters["depots_panel"] += 1
        page = QWidget()
        page.setObjectName("fakeDepotsPanel")
        depots_panels.append((dialog_arg, page))
        return page

    _orig_depots_panel = depots_mod.build_depots_panel
    depots_mod.build_depots_panel = _fake_depots_panel
    try:
        # is_atom gates Depots on without any decryption-key file/network.
        ddlg = g2.GameDetailsDialogV2(parent, {**game_data, "is_atom": True})
        live.append(ddlg)
        ddlg.show()
        app.processEvents()
        pump_for(app, 0.2)
        dpages = dict(ddlg._pages_info)
        check(getattr(ddlg, "_has_depots", False) and "Depots" in dpages
              and not depots_panels and counters["depots_panel"] == 0,
              "atom-gated dialog shows Depots but builds no panel at open")
        if "Depots" in dpages:
            dep_idx = dpages["Depots"]
            dentry = ddlg._lazy_pages[dep_idx]
            check(dentry["key"] == "depots" and not dentry["built"],
                  "Depots page is a lazy holder at open on the gated dialog")
            direct = ddlg._init_depots_tab()
            check(len(depots_panels) == 1 and depots_panels[0][0] is ddlg
                  and direct is depots_panels[0][1] and not dentry["built"],
                  "_init_depots_tab returns build_depots_panel(self) (fake panel)")
            direct.deleteLater()
            pump_for(app, 0.1)
            ddlg._tab_buttons[dep_idx].click()
            pump_for(app, 0.2)
            check(counters["depots_panel"] == 2 and len(depots_panels) == 2
                  and dentry["built"] and ddlg.stacked.currentIndex() == dep_idx
                  and holder_child(ddlg, dep_idx) is depots_panels[1][1]
                  and widget_visibly_sized(depots_panels[1][1]),
                  "first Depots selection places the returned panel in its holder")
            ddlg._tab_buttons[dpages["Overview"]].click()
            pump_for(app, 0.1)
            ddlg._tab_buttons[dep_idx].click()
            pump_for(app, 0.1)
            check(counters["depots_panel"] == 2
                  and holder_child(ddlg, dep_idx) is depots_panels[1][1],
                  "Depots panel not rebuilt on re-selection")
        ddlg.close()
        pump_for(app, 0.2)
    finally:
        depots_mod.build_depots_panel = _orig_depots_panel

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
