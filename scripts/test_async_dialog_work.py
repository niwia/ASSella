#!/usr/bin/env python3
"""Off-GUI dialog work: luafix download, recovered-manifest generation, batch uninstall.

Delayed offline fakes prove the GUI event loop stays alive (heartbeat QTimer
ticks recorded from inside the fake worker), success/failure/cancel/close
semantics, and that no real Steam, config, download or uninstall happens.

    PYTHONPATH=src QT_QPA_PLATFORM=offscreen python3 scripts/test_async_dialog_work.py
"""

import atexit
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Disk-isolated HOME/XDG/TMPDIR under .test_custom_work, set before any Qt
# app or settings/tempfile machinery initialises.
WORK_ROOT = REPO_ROOT / ".test_custom_work" / "async_dialog_work"
if WORK_ROOT.exists():
    shutil.rmtree(WORK_ROOT, ignore_errors=True)
for _sub in ("home", "xdg_config", "xdg_data", "xdg_cache", "runtime", "tmp"):
    (WORK_ROOT / _sub).mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(WORK_ROOT / "home")
os.environ["XDG_CONFIG_HOME"] = str(WORK_ROOT / "xdg_config")
os.environ["XDG_DATA_HOME"] = str(WORK_ROOT / "xdg_data")
os.environ["XDG_CACHE_HOME"] = str(WORK_ROOT / "xdg_cache")
os.environ["XDG_RUNTIME_DIR"] = str(WORK_ROOT / "runtime")
os.environ["TMPDIR"] = str(WORK_ROOT / "tmp")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
atexit.register(shutil.rmtree, WORK_ROOT, ignore_errors=True)

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
        print(f"  [ok] {label}")
    else:
        _failures.append(label)
        print(f"  [FAIL] {label}")
    return bool(cond)


class Heartbeat:
    """GUI-thread QTimer counter: ticks only advance while the loop pumps."""

    def __init__(self):
        from PyQt6.QtCore import QTimer

        self.ticks = 0
        self._timer = QTimer()
        self._timer.setInterval(10)
        self._timer.timeout.connect(self._tick)

    def _tick(self):
        self.ticks += 1

    def start(self):
        self.ticks = 0
        self._timer.start()

    def stop(self):
        self._timer.stop()


def make_fake_tmb(records):
    class FakeTMB:
        class StandardButton:
            Yes = 1
            No = 2

        @staticmethod
        def question(parent, title, text, *a, **kw):
            records["question"].append((title, text))
            return FakeTMB.StandardButton.Yes

        @staticmethod
        def information(parent, title, text, *a, **kw):
            records["info"].append((title, text))

        @staticmethod
        def warning(parent, title, text, *a, **kw):
            records["warning"].append((title, text))

        @staticmethod
        def critical(parent, title, text, *a, **kw):
            records["critical"].append((title, text))

    return FakeTMB


def fresh_records():
    return {"question": [], "info": [], "warning": [], "critical": []}


def pump_until(app, cond, timeout=15.0):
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


MAIN_IDENT = threading.get_ident()


# ---------------------------------------------------------------------------
# Source gates: the three owned sites must not spin processEvents any more.
# ---------------------------------------------------------------------------

def source_gates():
    print("=== source gates: no processEvents progress loops at owned sites ===")
    luafix_src = (SRC_DIR / "ui/dialogs/game_details/luafix_tab.py").read_text()
    seg = luafix_src.split("def on_apply_fix_clicked", 1)[1].split("def on_restore_fix_clicked", 1)[0]
    check("QApplication.processEvents()" not in seg, "luafix on_apply_fix_clicked: no processEvents")
    check("TaskRunner" in seg, "luafix on_apply_fix_clicked: uses retained TaskRunner")

    depot_src = (SRC_DIR / "ui/dialogs/depot_selection/dialog.py").read_text()
    check("processEvents" not in depot_src, "depot dialog: no processEvents anywhere")
    check("def _generate_recovered_manifests" in depot_src, "depot dialog: pure generation helper exists")
    check("_start_recovered_manifest_generation" in depot_src, "depot dialog: async generation starter exists")

    actions_src = (SRC_DIR / "ui/dialogs/library/actions.py").read_text()
    seg = actions_src.split("def _on_uninstall_selected", 1)[1].split("def _on_queue_selected", 1)[0]
    check("QApplication.processEvents()" not in seg, "batch uninstall: no processEvents")
    check("def _run_batch_uninstall" in actions_src, "batch uninstall: pure sequential helper exists")


# ---------------------------------------------------------------------------
# Luafix download (button-driven through the real tab wiring)
# ---------------------------------------------------------------------------

def luafix_scenarios(app, heartbeat):
    print("=== luafix download runs off the GUI thread ===")
    import ui.dialogs.game_details.luafix_tab as lf
    from PyQt6.QtWidgets import QDialog, QPushButton, QStackedWidget

    records = fresh_records()
    state = {"download": None, "calls": 0}
    apply_calls = []
    preview_calls = []

    class FakeTMB:
        class StandardButton:
            Yes = 1
            No = 2

        @staticmethod
        def question(parent, title, text, *a, **kw):
            records["question"].append((title, text))
            return FakeTMB.StandardButton.Yes

        @staticmethod
        def information(parent, title, text, *a, **kw):
            records["info"].append((title, text))

        @staticmethod
        def critical(parent, title, text, *a, **kw):
            records["critical"].append((title, text))

        @staticmethod
        def warning(parent, title, text, *a, **kw):
            records["warning"].append((title, text))

    class FakeAPI:
        @staticmethod
        def get_auth_status():
            return {"authenticated": True}

        @staticmethod
        def filter_fixes(raw, ignore_online=False):
            return list(raw)

        @staticmethod
        def download_fix_zip(fix_id, appid, progress_cb=None):
            state["calls"] += 1
            return state["download"](fix_id, appid, progress_cb)

    class FakeFixManager:
        @staticmethod
        def get_all_receipts(game_path):
            return []

        @staticmethod
        def apply_fix(**kw):
            apply_calls.append(kw)
            return True, "Applied 1 file(s)"

    class FakeSettings:
        def value(self, key, default=None, type=None):  # noqa: A002 - QSettings shape
            return default

    class FakeDetails(QDialog):
        def __init__(self, game_path):
            super().__init__()
            self.stacked = QStackedWidget(self)
            self.appid = "1234"
            self.game_data = {"install_path": game_path, "game_name": "Test Game"}
            self.settings = FakeSettings()
            self.status_messages = []

        def setStatusMessage(self, msg):
            self.status_messages.append(msg)

    def fake_preview(dialog, zip_path, title, game_name, game_path=None):
        preview_calls.append((str(zip_path), title, game_path))
        return ["file.txt"]

    orig_api, orig_fm = lf.LuaToolsAPI, lf.FixManager
    orig_tmb, orig_preview = lf.ThemedMessageBox, lf.show_fix_preview_dialog
    lf.LuaToolsAPI, lf.FixManager = FakeAPI, FakeFixManager
    lf.ThemedMessageBox, lf.show_fix_preview_dialog = FakeTMB, fake_preview

    def make_dialog():
        work = Path(tempfile.mkdtemp(dir=os.environ["TMPDIR"]))
        game_dir = work / "game"
        game_dir.mkdir()
        zip_path = work / "fix.zip"
        zip_path.write_bytes(b"PK-fake")
        dlg = FakeDetails(str(game_dir))
        dlg._cached_luafix_res = {
            "success": True,
            "fixes": [{
                "id": "fix1", "title": "Fix One", "fixFilename": "fix.zip",
                "tags": [], "createdAt": "2024-01-01", "description": "",
            }],
        }
        lf.init_luafix_tab(dlg)
        btns = [b for b in dlg.findChildren(QPushButton) if b.text() == "Apply Fix"]
        assert btns, "Apply Fix button rendered"
        return dlg, btns[0], zip_path

    def reset_records():
        for v in records.values():
            v.clear()
        apply_calls.clear()
        preview_calls.clear()
        state["calls"] = 0

    try:
        # -- success + heartbeat -------------------------------------------
        reset_records()
        ticks_seen = []
        idents = []

        def dl_success(fix_id, appid, progress_cb):
            idents.append(threading.get_ident())
            for i in range(1, 7):
                if progress_cb:
                    progress_cb(i * 100, 600)
                ticks_seen.append(heartbeat.ticks)
                time.sleep(0.04)
            return (state["zip"], None)

        dlg, btn, zip_path = make_dialog()
        state["zip"] = zip_path
        state["download"] = dl_success
        heartbeat.start()
        btn.click()
        ok = pump_until(app, lambda: bool(preview_calls or records["critical"]), 15)
        heartbeat.stop()
        check(ok, "luafix success: preview reached after async download")
        check(bool(apply_calls) and apply_calls[0]["selected_files"] == ["file.txt"],
              "luafix success: fix applied with preview selection")
        check(any(t == "Success" for t, _ in records["info"]), "luafix success: Success info shown on GUI")
        check(idents and idents[0] != MAIN_IDENT, "luafix success: download ran off GUI thread")
        check(ticks_seen and ticks_seen[-1] > ticks_seen[0],
              f"luafix success: heartbeat advanced during download {ticks_seen}")
        check(not zip_path.exists(), "luafix success: temp zip cleaned up after apply")
        dlg.deleteLater()
        pump_for(app, 0.2)

        # -- failure --------------------------------------------------------
        reset_records()
        state["download"] = lambda fix_id, appid, progress_cb: (time.sleep(0.05), (None, "boom offline"))[1]
        dlg, btn, _zip = make_dialog()
        btn.click()
        ok = pump_until(app, lambda: bool(records["critical"]), 15)
        check(ok and "boom offline" in records["critical"][0][1],
              "luafix failure: Download Failed critical with error text")
        check(not preview_calls and not apply_calls, "luafix failure: no preview/apply attempted")
        check(btn.isEnabled(), "luafix failure: Apply button re-enabled")
        dlg.deleteLater()
        pump_for(app, 0.2)

        # -- cancel from the progress dialog --------------------------------
        reset_records()
        from ui.dialogs.themed_progress_dialog import ThemedProgressDialog

        started = threading.Event()
        saw_cancel = threading.Event()

        def dl_slow(fix_id, appid, progress_cb):
            started.set()
            try:
                for i in range(40):
                    if progress_cb:
                        progress_cb(i * 100, 4000)
                    time.sleep(0.03)
            except BaseException:
                saw_cancel.set()
                raise
            return (state["zip"], None)

        dlg, btn, zip_path = make_dialog()
        state["zip"] = zip_path
        state["download"] = dl_slow
        btn.click()
        btn.click()  # disabled while running: must not start a second job
        check(pump_until(app, started.is_set, 15), "luafix cancel: download started")
        progs = dlg.findChildren(ThemedProgressDialog)
        check(len(progs) == 1, "luafix cancel: progress dialog present")
        if progs:
            progs[0].cancel()
        ok = pump_until(app, lambda: btn.isEnabled(), 15)
        check(ok, "luafix cancel: button re-enabled after settle")
        check(saw_cancel.is_set(), "luafix cancel: worker aborted between chunks, not terminated")
        check(state["calls"] == 1, "luafix cancel: exactly one download job ran")
        check(not records["critical"] and not preview_calls and not apply_calls,
              "luafix cancel: no error/preview/apply after cancel")
        dlg.deleteLater()
        pump_for(app, 0.2)

        # -- owner closed mid-download --------------------------------------
        reset_records()
        started2 = threading.Event()
        finished2 = threading.Event()
        saw_close_cancel = threading.Event()
        state["download"] = None

        def dl_close(fix_id, appid, progress_cb):
            started2.set()
            try:
                for i in range(30):
                    if progress_cb:
                        progress_cb(i * 100, 3000)
                    time.sleep(0.03)
                return (state["zip"], None)
            except BaseException:
                saw_close_cancel.set()
                raise
            finally:
                finished2.set()

        dlg, btn, zip_path = make_dialog()
        state["zip"] = zip_path
        state["download"] = dl_close
        btn.click()
        check(pump_until(app, started2.is_set, 15), "luafix close: download started")
        before = (len(records["info"]), len(records["critical"]), len(preview_calls))
        dlg.close()
        dlg.deleteLater()
        check(pump_until(app, finished2.is_set, 20), "luafix close: worker finished in background (bounded)")
        pump_for(app, 0.5)
        check(saw_close_cancel.is_set(), "luafix close: download aborted between chunks after owner close")
        after = (len(records["info"]), len(records["critical"]), len(preview_calls))
        check(before == after, "luafix close: no late UI on closed owner")
    finally:
        lf.LuaToolsAPI, lf.FixManager = orig_api, orig_fm
        lf.ThemedMessageBox, lf.show_fix_preview_dialog = orig_tmb, orig_preview


# ---------------------------------------------------------------------------
# Depot recovered-manifest generation
# ---------------------------------------------------------------------------

def _stub_db_manager():
    if "managers.db_manager" in sys.modules:
        return

    class _FakeDatabaseManager:
        def __init__(self, *a, **kw):
            pass

        def get_depot_enrichments(self, app_id):
            return {}

        def get_app_info(self, app_id):
            return None

        def get_header_url(self, app_id):
            return ""

        def save_depot_enrichments(self, *a, **kw):
            pass

        def upsert_app_info(self, *a, **kw):
            pass

        def clear_missing_hubcap_depot(self, *a, **kw):
            pass

        def get_missing_hubcap_depots(self, app_id):
            return []

    mod = types.ModuleType("managers.db_manager")
    mod.DatabaseManager = _FakeDatabaseManager
    sys.modules["managers.db_manager"] = mod


class _FakeSig:
    def connect(self, *a, **kw):
        pass


def depot_scenarios(app, heartbeat):
    print("=== depot recovered-manifest generation runs off the GUI thread ===")
    _stub_db_manager()
    from unittest.mock import patch

    import ui.dialogs.depot_selection._mixins.selection as selection_mod
    import ui.dialogs.depot_selection.dialog as depot_mod
    from core.steamdb_scraper import SteamDBScraper  # noqa: F401  (import parity with construction)
    from ui.dialogs.depot_selection.depot_metadata import manifest_dirs
    from ui.dialogs.depot_selection.dialog import DepotSelectionDialog, _generate_recovered_manifests
    from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
    from utils.image_fetcher import ImageFetcher
    from utils.settings import get_settings

    get_settings().setValue("use_classic_depot_selector", True)
    get_settings().sync()

    dirs = [Path(d) for d in manifest_dirs()]

    def clean_manifests():
        for d in dirs:
            d.mkdir(parents=True, exist_ok=True)
            for p in d.glob("*.manifest"):
                p.unlink()

    # -- pure helper semantics (no dialog) ----------------------------------
    print("--- helper: partial failure, cancel between items, progress order ---")
    clean_manifests()
    calls = []
    progress_seen = []

    def gen_helper(did, mid):
        calls.append(did)
        if did == "2001":
            return None, "nope"
        if did == "2002":
            raise RuntimeError("kaboom")
        return b"bytes-" + did.encode(), None

    items = [("2000", "900"), ("2001", "901"), ("2002", "902"), ("2003", "903")]
    result = _generate_recovered_manifests(
        items, dirs, threading.Event(),
        progress_cb=lambda i, t, d: progress_seen.append((i, t, d)),
        generate_fn=gen_helper,
    )
    check(result["generated"] == {"2000": "900", "2003": "903"},
          "helper: successes collected despite failures")
    check([d for d, _ in result["failed"]] == ["2001", "2002"],
          "helper: returned failure and raised failure both collected")
    check(progress_seen == [(0, 4, "2000"), (1, 4, "2001"), (2, 4, "2002"), (3, 4, "2003")],
          "helper: progress reported before each item, in order")
    check(all((d / "2000_900.manifest").exists() for d in dirs),
          "helper: manifest written to both cache dirs")

    pre_cancelled = threading.Event()
    pre_cancelled.set()
    calls.clear()
    result = _generate_recovered_manifests(items, dirs, pre_cancelled, generate_fn=gen_helper)
    check(result["cancelled"] is True and calls == [] and result["generated"] == {},
          "helper: pre-cancelled run generates nothing")

    # -- real dialog accept wiring ------------------------------------------
    class FakeEditionThread:
        def __init__(self, app_id, depots, language="english"):
            self.resolved = _FakeSig()
            self.finished = _FakeSig()

        def start(self):
            pass

    class FakePyThread:
        def __init__(self, target=None, daemon=None, **kw):
            pass

        def start(self):
            pass

    from PyQt6.QtCore import Qt

    records = fresh_records()
    orig_tmb = depot_mod.ThemedMessageBox
    depot_mod.ThemedMessageBox = make_fake_tmb(records)

    import core.morrenus_api as morrenus_mod
    import utils.manifest_resolver as resolver_mod

    orig_generate = morrenus_mod.generate_single_manifest
    orig_sanitize = resolver_mod.sanitize_manifest_bytes
    resolver_mod.sanitize_manifest_bytes = lambda b: b"SAN:" + b

    def make_dialog():
        depots = {
            "1000": {"desc": "Depot 1000", "manifest_id": "111"},
            "1001": {"desc": "Depot 1001", "manifest_id": "222"},
        }
        with patch.object(threading, "Thread", FakePyThread), \
                patch.object(selection_mod, "_EditionResolveThread", FakeEditionThread), \
                patch.object(ImageFetcher, "start", lambda self: None):
            dlg = DepotSelectionDialog(
                "1234", "Recovered Game", depots, header_url="",
                show_storage=False, is_single_depot=False,
                branch="public", branches={"public": {"buildid": "777"}},
                current_build_id="777",
            )
        for row in range(dlg.table_widget.rowCount()):
            item = dlg.table_widget.item(row, 0)
            if item is not None and str(item.data(Qt.ItemDataRole.UserRole)) in ("1000", "1001"):
                item.setCheckState(Qt.CheckState.Checked)
        dlg._recovered_depots_map = {"1000": "999", "1001": "888"}
        dlg._verify_executable_selection = lambda selected: True
        return dlg

    try:
        with patch.object(ImageFetcher, "promote_to_permanent_cache", lambda *a, **kw: None):
            # -- success + heartbeat -------------------------------------
            clean_manifests()
            ticks_seen = []
            idents = []
            gen_calls = []

            def gen_ok(did, mid):
                gen_calls.append(did)
                idents.append(threading.get_ident())
                ticks_seen.append(heartbeat.ticks)
                time.sleep(0.05)
                return b"bytes-" + did.encode(), None

            morrenus_mod.generate_single_manifest = gen_ok
            dlg = make_dialog()
            heartbeat.start()
            dlg.accept()
            check(dlg.result() == 0, "depot success: accept() returned before generation finished")
            ok = pump_until(app, lambda: dlg.result() == 1, 15)
            heartbeat.stop()
            check(ok, "depot success: dialog accepted after generation settled")
            check(dlg._manifest_overrides == {"1000": "999", "1001": "888"},
                  "depot success: overrides committed for both depots")
            check(gen_calls == ["1000", "1001"], "depot success: both manifests generated")
            check(all(i != MAIN_IDENT for i in idents), "depot success: generation ran off GUI thread")
            check(ticks_seen and ticks_seen[-1] > ticks_seen[0],
                  f"depot success: heartbeat advanced during generation {ticks_seen}")
            check(all((d / "1000_999.manifest").read_bytes() == b"SAN:bytes-1000" for d in dirs),
                  "depot success: sanitized manifests written to both cache dirs")
            dlg.deleteLater()
            pump_for(app, 0.2)

            # -- cancel between items ------------------------------------
            clean_manifests()
            started = threading.Event()
            gen_calls.clear()

            def gen_slow_first(did, mid):
                gen_calls.append(did)
                started.set()
                time.sleep(0.3 if did == "1000" else 0.02)
                return b"bytes-" + did.encode(), None

            morrenus_mod.generate_single_manifest = gen_slow_first
            dlg = make_dialog()
            dlg.accept()
            check(pump_until(app, started.is_set, 15), "depot cancel: generation started")
            progs = dlg.findChildren(ThemedProgressDialog)
            check(len(progs) == 1, "depot cancel: progress dialog present")
            if progs:
                progs[0].cancel()
            runner = dlg._manifest_generation_runner
            ok = pump_until(app, lambda: not runner.is_running(), 15)
            pump_for(app, 0.3)
            check(ok, "depot cancel: worker settled after in-flight item")
            check(dlg.result() == 0, "depot cancel: dialog did not accept")
            check(gen_calls == ["1000"], "depot cancel: second depot never generated")
            check(dlg._manifest_overrides == {"1000": "999"},
                  "depot cancel: completed item override kept for resume")
            dlg.deleteLater()
            pump_for(app, 0.2)

            # -- owner closed mid-generation ------------------------------
            clean_manifests()
            started = threading.Event()
            gen_calls.clear()

            def gen_close(did, mid):
                gen_calls.append(did)
                started.set()
                time.sleep(0.25)
                return b"bytes-" + did.encode(), None

            morrenus_mod.generate_single_manifest = gen_close
            dlg = make_dialog()
            dlg.accept()
            check(pump_until(app, started.is_set, 15), "depot close: generation started")
            dlg.close()
            dlg.deleteLater()
            pump_for(app, 1.5)
            check(gen_calls == ["1000"], "depot close: no further generation after close (cancelled between items)")
            try:
                accepted = dlg.result() == 1
            except Exception:
                accepted = False  # C++ side deleted: certainly not accepted late
            check(not accepted, "depot close: no late accept on closed owner")
    finally:
        morrenus_mod.generate_single_manifest = orig_generate
        resolver_mod.sanitize_manifest_bytes = orig_sanitize
        depot_mod.ThemedMessageBox = orig_tmb


# ---------------------------------------------------------------------------
# Batch uninstall (real mixin method on a minimal host widget)
# ---------------------------------------------------------------------------

def uninstall_scenarios(app, heartbeat):
    print("=== batch uninstall runs off the GUI thread ===")
    import ui.dialogs.library.actions as actions_mod
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QListWidget, QListWidgetItem, QPushButton, QWidget
    from ui.dialogs.library.actions import LibraryActionsMixin
    from ui.dialogs.themed_progress_dialog import ThemedProgressDialog

    records = fresh_records()
    orig_tmb = actions_mod.ThemedMessageBox
    actions_mod.ThemedMessageBox = make_fake_tmb(records)

    class FakeGameManager:
        def __init__(self):
            self.calls = []       # (appid, kwargs, ident)
            self.behavior = {}    # appid -> "ok" | "fail" | "raise"
            self.delays = {}      # appid -> seconds
            self.ticks_seen = []

        def uninstall_game(self, game_data, **kw):
            appid = str(game_data.get("appid"))
            self.calls.append((appid, dict(kw), threading.get_ident()))
            self.ticks_seen.append(heartbeat.ticks)
            time.sleep(self.delays.get(appid, 0.02))
            mode = self.behavior.get(appid, "ok")
            if mode == "fail":
                return False, "denied"
            if mode == "raise":
                raise RuntimeError("kaboom")
            return True, None

    class Host(LibraryActionsMixin, QWidget):
        def __init__(self, gm):
            super().__init__()
            self.games_list = QListWidget(self)
            self.select_mode_button = QPushButton("select", self)
            self.select_mode_button.setCheckable(True)
            self._selected_appids = set()
            self._select_mode = True
            self._details_dialog = None
            self.game_manager = gm
            self.refreshed = 0
            for appid, name in (("10", "Alpha"), ("11", "Beta"), ("12", "Gamma")):
                item = QListWidgetItem(name, self.games_list)
                item.setData(Qt.ItemDataRole.UserRole,
                             {"appid": appid, "game_name": name})
                self._selected_appids.add(appid)

        def _refresh_game_list(self):
            self.refreshed += 1

    def reset():
        for v in records.values():
            v.clear()

    try:
        # -- success + failures + duplicate guard + heartbeat -------------
        reset()
        gm = FakeGameManager()
        gm.behavior = {"11": "fail", "12": "raise"}
        gm.delays = {"10": 0.12, "11": 0.12, "12": 0.12}
        host = Host(gm)
        heartbeat.start()
        host._on_uninstall_selected()
        questions_after_first = len(records["question"])
        host._on_uninstall_selected()  # duplicate while running: no prompt, no job
        check(len(records["question"]) == questions_after_first == 1,
              "uninstall: duplicate invocation while running is refused before prompting")
        ok = pump_until(app, lambda: host.refreshed >= 1, 15)
        heartbeat.stop()
        check(ok, "uninstall: completion refresh ran on GUI")
        check([c[0] for c in gm.calls] == ["10", "11", "12"],
              "uninstall: every selected game attempted once, in order")
        check(all(c[1] == {"remove_compatdata": False, "remove_saves": False, "remove_sls": False}
                  for c in gm.calls),
              "uninstall: exact legacy kwargs preserved (config/Stealth behaviour inside uninstall_game)")
        check(all(c[2] != MAIN_IDENT for c in gm.calls),
              "uninstall: ran off GUI thread")
        check(gm.ticks_seen and gm.ticks_seen[-1] > gm.ticks_seen[0],
              f"uninstall: heartbeat advanced during batch {gm.ticks_seen}")
        check(len(records["warning"]) == 1 and records["warning"][0][0] == "Uninstall Summary",
              "uninstall: summary warning shown on GUI")
        summary = records["warning"][0][1] if records["warning"] else ""
        check("Successfully uninstalled 1 games." in summary
              and "Beta (denied)" in summary and "Gamma (kaboom)" in summary,
              "uninstall: summary reports success count and both failure shapes")
        check(host._select_mode is False and not host.select_mode_button.isChecked(),
              "uninstall: select mode exited on completion")
        host.deleteLater()
        pump_for(app, 0.2)

        # -- cancel between items ------------------------------------------
        reset()
        gm = FakeGameManager()
        gm.delays = {"10": 0.3}
        host = Host(gm)
        host._on_uninstall_selected()
        check(pump_until(app, lambda: len(gm.calls) >= 1, 15), "uninstall cancel: first game in flight")
        progs = host.findChildren(ThemedProgressDialog)
        check(len(progs) == 1, "uninstall cancel: progress dialog present")
        if progs:
            progs[0].cancel()
        ok = pump_until(app, lambda: host.refreshed >= 1, 15)
        pump_for(app, 0.3)
        check(ok, "uninstall cancel: settled with summary/refresh")
        check([c[0] for c in gm.calls] == ["10"],
              "uninstall cancel: remaining games not attempted, in-flight game finished (no termination)")
        check(any("Successfully uninstalled all 1 selected" in t for _, t in records["info"]),
              "uninstall cancel: completion info shown for the finished game")
        host.deleteLater()
        pump_for(app, 0.2)

        # -- owner closed mid-batch -----------------------------------------
        reset()
        gm = FakeGameManager()
        gm.delays = {"10": 0.25, "11": 0.05, "12": 0.05}
        host = Host(gm)
        host._on_uninstall_selected()
        check(pump_until(app, lambda: len(gm.calls) >= 1, 15), "uninstall close: batch started")
        host.close()
        host.deleteLater()
        pump_for(app, 1.5)
        check([c[0] for c in gm.calls] == ["10"],
              "uninstall close: stopped between items after owner close (in-flight game finished, not terminated)")
        check(not records["info"] and not records["warning"] and not records["critical"],
              "uninstall close: no late UI on closed owner")
    finally:
        actions_mod.ThemedMessageBox = orig_tmb


def main() -> int:
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    heartbeat = Heartbeat()

    source_gates()
    luafix_scenarios(app, heartbeat)
    depot_scenarios(app, heartbeat)
    uninstall_scenarios(app, heartbeat)

    pump_for(app, 0.3)
    print()
    if _failures:
        print(f"FAILED ({len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL ASYNC DIALOG WORK TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
