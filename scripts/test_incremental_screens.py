#!/usr/bin/env python3
"""Incremental screen updates: library deferred enrichment, dashboard
reconciliation, and the SVG icon cache.

Proves (offscreen, fake settings/managers, gated fake scans — no real
Steam, config, network or downloads):

* Library: the first chunk paints *before* the slow pre-scans run; the
  scans run on the dialog's managed executor (not the GUI thread); results
  are applied in place (same row widgets, badges/manifest labels refreshed,
  pending games slotted into sorted position both mid-stream and after
  streaming finished, live search filter honoured); a stale generation's
  enrichment is discarded and re-applying one generation is idempotent.
* Dashboard: update/history rows are reconciled instead of rebuilt —
  unchanged rows keep widget identity across reorder/rename/running-state
  changes, removals delete only the vanished row, and clicks (Sync Keys
  button, history row) still target the right AppID.
* SVG icons: identical requests hit a bounded cache; colour (theme) and
  size are part of the key; editing the SVG file invalidates the stale
  entry.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_incremental_screens.py
"""

import os
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# Disk-isolated HOME/XDG before any Qt/settings machinery initialises.
WORK_ROOT = Path(tempfile.mkdtemp(prefix="assella_incremental_screens_"))
for _sub in ("home", "xdg_config", "xdg_data", "runtime"):
    (WORK_ROOT / _sub).mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(WORK_ROOT / "home")
os.environ["XDG_CONFIG_HOME"] = str(WORK_ROOT / "xdg_config")
os.environ["XDG_DATA_HOME"] = str(WORK_ROOT / "xdg_data")
os.environ["XDG_RUNTIME_DIR"] = str(WORK_ROOT / "runtime")
os.environ["QT_QPA_PLATFORM"] = "offscreen"

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6 import sip  # noqa: E402
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, pyqtSignal  # noqa: E402
from PyQt6.QtGui import QMouseEvent  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QWidget,
)

_failures = []
PASSED = 0
MAIN_IDENT = threading.get_ident()


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return bool(cond)


def _pump(app):
    app.processEvents()
    # Deferred deletions (deleteLater) need an explicit posted-events pass
    # under the offscreen platform in some pump loops.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def pump_until(app, cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _pump(app)
        if cond():
            return True
        time.sleep(0.005)
    _pump(app)
    try:
        return bool(cond())
    except Exception:
        return False


def pump_for(app, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _pump(app)
        time.sleep(0.005)
    _pump(app)


class FakeSettings:
    """Dict-backed stand-in with the QSettings.value/allKeys shape used here."""

    def __init__(self, data=None):
        self._data = dict(data or {})

    def value(self, key, default=None, type=None):  # noqa: A002 - Qt shape
        value = self._data.get(key, default)
        if type is bool:
            return bool(value)
        if type is int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return default
        if type is str:
            return str(value) if value is not None else default
        return value

    def allKeys(self):  # noqa: N802 - Qt shape
        return list(self._data.keys())

    def setValue(self, key, value):  # noqa: N802
        self._data[key] = value

    def sync(self):
        pass


def layout_widgets(layout):
    widgets = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        widget = item.widget() if item is not None else None
        if widget is not None:
            widgets.append(widget)
    return widgets


# ---------------------------------------------------------------------------
# Source gates
# ---------------------------------------------------------------------------

def source_gates():
    print("=== source gates ===")
    filter_src = (SRC_DIR / "ui/dialogs/library/filter_sort.py").read_text()
    refresh_seg = filter_src.split("def _refresh_game_list", 1)[1].split(
        "def _compute_deferred_enrichment", 1
    )[0]
    check("build_prewarmed_workshop_keys()" not in refresh_seg,
          "library: workshop prewarm no longer runs inside _refresh_game_list")
    check("get_pending_atom_games(" not in refresh_seg
          and "get_pending_assella_games(" not in refresh_seg,
          "library: pending scans no longer run inside _refresh_game_list")
    check("os.scandir(manifests_dir)" not in refresh_seg,
          "library: manifest pre-scan no longer runs inside _refresh_game_list")
    check("_submit_deferred_enrichment(" in refresh_seg,
          "library: refresh submits deferred enrichment after the first chunk")
    compute_seg = filter_src.split("def _compute_deferred_enrichment", 1)[1].split(
        "def _submit_deferred_enrichment", 1
    )[0]
    check("self.games_list" not in compute_seg and "GameItemWidget(" not in compute_seg,
          "library: enrichment compute touches no Qt widgets")

    term_src = (SRC_DIR / "ui/widgets/simplified_terminal.py").read_text()
    check("clear_layout(self.updates_scroll_layout)" not in term_src,
          "dashboard: updates list is no longer clear+rebuilt")
    check("clear_layout(self.history_scroll_layout)" not in term_src,
          "dashboard: history list is no longer clear+rebuilt")

    color_src = (SRC_DIR / "utils/color_utils.py").read_text()
    check("_SVG_ICON_CACHE_MAX" in color_src and "OrderedDict" in color_src,
          "svg: bounded LRU cache present in make_svg_icon")


# ---------------------------------------------------------------------------
# Library deferred enrichment
# ---------------------------------------------------------------------------

class _TabBarStub:
    def __init__(self):
        self.counts = {}

    def update_counts(self, accela=None, atom=None, steam=None):
        for key, value in (("accela", accela), ("atom", atom), ("steam", steam)):
            if value is not None:
                self.counts[key] = value


class _LibraryHost:
    pass


def make_library_host(app, games, settings_data, tab, sort_data):
    from concurrent.futures import ThreadPoolExecutor

    from ui.dialogs.library.filter_sort import LibraryFilterSortMixin

    class LibraryHost(LibraryFilterSortMixin, QWidget):
        def __init__(self):
            super().__init__()
            self._closing = False
            self._refreshing = False
            self._active_tab = tab
            self._steam_tab_games = []
            self._steam_scan_in_progress = False
            self.game_manager = SimpleNamespace(get_all_games=lambda: list(games))
            self.settings = FakeSettings(settings_data)
            self.executor = ThreadPoolExecutor(max_workers=3)
            self._active_fetchers = {}
            self._image_fetch_queue = deque()
            self._current_fetches = 0
            self._image_cache = {}
            self._items_by_appid = {}
            self._manifest_mtimes = {}
            self._pending_image_fetches = []
            self._select_mode = False
            self._selected_appids = set()
            self.accent_color = "#a1c9fd"
            self.background_color = "#111318"
            self.applist_2_0_enabled = True
            self.games_list = QListWidget(self)
            self.search_input = QLineEdit(self)
            self.sort_combo = QComboBox(self)
            for label, data in (
                ("Pinned First", "pinned_first"),
                ("Has Update First", "update_first"),
                ("DLC Only First", "dlc_only_first"),
                ("Name (A-Z)", "name_asc"),
                ("Name (Z-A)", "name_desc"),
                ("Size (Smallest)", "size_asc"),
                ("Size (Largest)", "size_desc"),
                ("AppID", "appid"),
            ):
                self.sort_combo.addItem(label, data)
            idx = self.sort_combo.findData(sort_data)
            if idx != -1:
                self.sort_combo.setCurrentIndex(idx)
            self.tab_bar = _TabBarStub()
            self.info_label = QLabel(self)
            self.image_starts = 0

        def _start_pending_image_fetches(self):
            self.image_starts += 1
            self._pending_image_fetches.clear()

    host = LibraryHost()
    host.resize(900, 600)
    host.show()
    app.processEvents()
    return host


class EnrichmentFakes:
    """Gated stand-ins for the deferred scans; records calling thread."""

    def __init__(self):
        self.gate = threading.Event()
        self.gate.set()
        self.started = threading.Event()
        self.idents = []
        self.pending_atom = []
        self.pending_assella = []
        self.ws_keys = {"111"}

    def _wait(self):
        self.idents.append(threading.get_ident())
        self.started.set()
        self.gate.wait(timeout=15)

    def build_ws_keys(self):
        self._wait()
        return set(self.ws_keys)

    def pending_atom_games(self, installed_appids, plugin_lib=None, **_kw):
        self._wait()
        return list(self.pending_atom)

    def pending_assella_games(self, installed_appids, cfg_path=None,
                              plugin_lib=None, dlc_only_cache=None, **_kw):
        self._wait()
        return list(self.pending_assella)


def library_patches(fakes):
    def fake_ws_missing(appid, game_data=None, prewarmed_keys=None, **_kw):
        # Missing until the prewarm lands, present afterwards.
        return prewarmed_keys is None

    missing_zip = WORK_ROOT / "no-such-manifest.zip"
    return [
        mock.patch("utils.workshop_helpers.build_prewarmed_workshop_keys", fakes.build_ws_keys),
        mock.patch("utils.workshop_helpers.is_workshop_key_missing", fake_ws_missing),
        mock.patch("utils.atom_pending.get_pending_atom_games", fakes.pending_atom_games),
        mock.patch("utils.assella_pending.get_pending_assella_games", fakes.pending_assella_games),
        mock.patch("utils.plugin_games.get_all_plugin_games", return_value={}),
        mock.patch("utils.plugin_games.is_plugin_game", return_value=False),
        mock.patch("core.steam_helpers.get_owned_steam_appids", return_value=set()),
        mock.patch("utils.yaml.apps.get_additional_apps", return_value=[]),
        mock.patch("core.ratings.prefetch_protondb_for_appids", lambda appids: None),
        mock.patch("core.morrenus_api.get_manifest_zip_path", lambda appid, branch=None: missing_zip),
        mock.patch("core.morrenus_api.get_selected_branch", lambda appid: "public"),
    ]


def row_appids(host):
    from PyQt6.QtCore import Qt as _Qt

    appids = []
    for i in range(host.games_list.count()):
        item = host.games_list.item(i)
        data = item.data(_Qt.ItemDataRole.UserRole) if item else None
        appids.append(str(data.get("appid", "")) if isinstance(data, dict) else None)
    return appids


def row_widget(host, appid):
    from PyQt6.QtWidgets import QListWidget as _LW  # noqa: F401 (clarity)

    for i in range(host.games_list.count()):
        item = host.games_list.item(i)
        data = item.data(Qt.ItemDataRole.UserRole) if item else None
        if isinstance(data, dict) and str(data.get("appid", "")) == str(appid):
            return host.games_list.itemWidget(item)
    return None


def library_scenarios(app):
    print("=== library: deferred enrichment (chunked merge + badges) ===")
    from ui.dialogs.library.filter_sort import TAB_ATOM, TAB_ACCELA  # noqa: F401

    # A hubcap manifest zip for appid 111 so the mtime scan has something to find.
    manifests_dir = WORK_ROOT / "xdg_data" / "ACCELA" / "hubcap_manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    zip_path = manifests_dir / "accela_fetch_111.zip"
    zip_path.write_bytes(b"fake")
    zip_mtime = time.time() - 3600
    os.utime(zip_path, (zip_mtime, zip_mtime))

    atom_games = [
        {
            "appid": str(110 + i),
            "game_name": f"Game{i:02d}",
            "is_atom": True,
            "is_accela_install": False,
            "update_status": "at0m",
            "size_on_disk": 1000,
        }
        for i in range(1, 11)
    ]
    def _pending_atom(appid, name):
        return {
            "appid": appid,
            "game_name": name,
            "is_atom": True,
            "is_vapor": True,
            "is_plugin_game": True,
            "atom_pending": True,
            "update_status": "at0m",
            "size_on_disk": 0,
        }

    # Multiple pendings across every position relative to the 8 loaded rows
    # (Game01..Game08): before the first loaded row (900), between loaded
    # rows near the end (901, combined index 8 == loaded *count* — the old
    # boundary bug appended it after the last loaded row), immediately
    # after the last loaded row (902), and after all remaining games (903).
    pendings = [
        _pending_atom("900", "Aardvark Pending"),
        _pending_atom("901", "Game07 Pending"),
        _pending_atom("902", "Game08 Pending"),
        _pending_atom("903", "Zebra Pending"),
    ]
    pending_ids = {g["appid"] for g in pendings}

    fakes = EnrichmentFakes()
    fakes.pending_atom = list(pendings)
    fakes.gate.clear()

    host = make_library_host(app, atom_games, {}, TAB_ATOM, "name_asc")
    patches = library_patches(fakes)
    for p in patches:
        p.start()
    try:
        host._refresh_game_list()
        # First paint already happened, synchronously, before any scan ran.
        check(host.games_list.count() == 8,
              "library: initial chunk (8 rows) painted synchronously")
        check(host._prewarmed_ws_keys is None,
              "library: workshop keys not yet prewarmed at first paint")
        check(host._pending_atom_games == [] and host._pending_assella_games == [],
              "library: pending lists empty until the scan lands")
        check(pump_until(app, fakes.started.is_set, 5),
              "library: deferred scan started on the worker")
        check(fakes.idents and all(i != MAIN_IDENT for i in fakes.idents),
              "library: deferred scans ran off the GUI thread")
        check(host.games_list.count() == 8,
              "library: still only the initial chunk while the scan is gated")

        first_widgets = [
            host.games_list.itemWidget(host.games_list.item(i))
            for i in range(host.games_list.count())
        ]
        widget111 = row_widget(host, "111")
        check(widget111 is not None and widget111.status_label.text() == "No workshop key",
              "library: pre-enrichment badge reflects the un-prewarmed state")
        check(widget111.manifest_label.text() == "Manifest: Not Found",
              "library: pre-enrichment manifest label uses the fallback")

        # Apply while streaming is still in flight (real worker still gated):
        # pending must merge into the tracked tail, not append at the end.
        gen = host._load_generation
        host._apply_deferred_enrichment(gen, {
            "ws_keys": {"111"},
            "manifest_mtimes": {"111": zip_mtime},
            "pending_atom": list(pendings),
            "pending_assella": [],
        })
        tail_names = [g.get("game_name") for g in (host._chunk_remaining or [])]
        check(tail_names == ["Game08 Pending", "Game09", "Game10", "Zebra Pending"],
              f"library: chunk tail is the true suffix after the last loaded row ({tail_names})")
        check(row_appids(host) == ["900", "111", "112", "113", "114", "115", "116", "117", "901", "118"],
              f"library: pendings before the last loaded row inserted at their slots ({row_appids(host)})")
        check(row_widget(host, "111") is widget111
              and widget111.status_label.text() == "[AT0-M]",
              "library: badge refreshed in place on the same widget")
        check("Cached" in widget111.manifest_label.text(),
              "library: manifest label refreshed in place from the mtime scan")

        fakes.gate.set()
        check(pump_until(app, lambda: host.games_list.count() == 14, 10),
              "library: streaming completes with all pending rows included")
        expected = ["900", "111", "112", "113", "114", "115", "116", "117",
                    "901", "118", "902", "119", "120", "903"]
        check(row_appids(host) == expected,
              f"library: final row order is fully sorted incl. pendings across the boundary ({row_appids(host)})")
        survivors = [
            host.games_list.itemWidget(host.games_list.item(i))
            for i in range(host.games_list.count())
            if row_appids(host)[i] not in pending_ids
        ]
        check(all(a is b for a, b in zip(first_widgets, survivors[:8])),
              "library: initial-chunk widget identities survive enrichment")
        check(host.tab_bar.counts.get("atom") == 14,
              "library: tab count topped up with the pending games")
        widget901 = row_widget(host, "901")
        check(widget901 is not None
              and widget901.status_label.text() == "Added · not downloaded",
              "library: pending AT0-M row shows its pending badge")
    finally:
        fakes.gate.set()
        for p in patches:
            p.stop()
        host.executor.shutdown(wait=True)
        host.close()
        host.deleteLater()
        pump_for(app, 0.2)

    print("=== library: deferred enrichment (insert after streaming, pinned sort, search) ===")
    accela_games = [
        {"appid": "111", "game_name": "Alpha", "is_accela_install": True,
         "update_status": "up_to_date", "size_on_disk": 1000},
        {"appid": "222", "game_name": "Zulu Pinned", "is_accela_install": True,
         "update_status": "up_to_date", "size_on_disk": 2000},
    ]
    pending333 = {
        "appid": "333",
        "game_name": "Mid Pending",
        "is_accela_install": True,
        "assella_pending": True,
        "update_status": "not_downloaded",
        "size_on_disk": 0,
    }
    settings_data = {
        "pin_build/222": True,
        "installed_buildid/222": "777",
        "installed_branch/222": "public",
    }
    fakes = EnrichmentFakes()
    fakes.pending_assella = [pending333]
    fakes.gate.clear()

    host = make_library_host(app, accela_games, settings_data, TAB_ACCELA, "pinned_first")
    host.search_input.setText("Pending")
    patches = library_patches(fakes)
    for p in patches:
        p.start()
    try:
        host._refresh_game_list()
        check(host.games_list.count() == 2 and row_appids(host) == ["222", "111"],
              "library: pinned-first order correct at first paint (settings caches stay sync)")
        check(row_widget(host, "222").pinned_build_label.text() == "Build: 777",
              "library: pinned badge correct at first paint")
        widget111 = row_widget(host, "111")
        widget222 = row_widget(host, "222")
        gen = host._load_generation
        check(pump_until(app, lambda: not host._is_chunking, 5),
              "library: streaming finished before enrichment lands")

        fakes.gate.set()
        check(pump_until(app, lambda: host.games_list.count() == 3, 10),
              "library: pending row inserted after streaming finished")
        check(row_appids(host) == ["222", "111", "333"],
              f"library: pending inserted at its pinned-first position ({row_appids(host)})")
        check(row_widget(host, "111") is widget111 and row_widget(host, "222") is widget222,
              "library: installed widget identities survive pending insertion")
        pending_item = host.games_list.item(2)
        check(not pending_item.isHidden()
              and host.games_list.item(0).isHidden()
              and host.games_list.item(1).isHidden(),
              "library: live search filter honoured for the inserted pending row")
        check("Showing 1 of 3" in host.info_label.text(),
              f"library: info label recounts with pending ({host.info_label.text()!r})")
        check(host.tab_bar.counts.get("accela") == 3,
              "library: ASSella tab count topped up with the pending game")

        # Stale generation: discarded, nothing changes.
        stale999 = dict(pending333, appid="444", game_name="Stale Pending")
        host._apply_deferred_enrichment(gen - 1, {
            "ws_keys": set(), "manifest_mtimes": {},
            "pending_atom": [], "pending_assella": [stale999],
        })
        pump_for(app, 0.2)
        check(row_appids(host) == ["222", "111", "333"]
              and [g.get("appid") for g in host._pending_assella_games] == ["333"],
              "library: stale-generation enrichment is discarded")
        # Idempotent re-apply of the current generation: no duplicate rows.
        host._apply_deferred_enrichment(gen, {
            "ws_keys": {"111"}, "manifest_mtimes": {},
            "pending_atom": [], "pending_assella": [pending333],
        })
        pump_for(app, 0.2)
        check(row_appids(host) == ["222", "111", "333"],
              "library: re-applying the same generation does not duplicate pending rows")
    finally:
        fakes.gate.set()
        for p in patches:
            p.stop()
        host.executor.shutdown(wait=True)
        host.close()
        host.deleteLater()
        pump_for(app, 0.2)


# ---------------------------------------------------------------------------
# Dashboard reconciliation
# ---------------------------------------------------------------------------

class _FakeGameManager(QObject):
    library_updated = pyqtSignal()
    game_update_status_changed = pyqtSignal(str, str)
    scan_complete = pyqtSignal(int)
    update_check_started = pyqtSignal()
    all_updates_checked = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.games = []
        self.is_scanning = False
        self.manifest_check_task = None
        self.manifest_check_runner = None


class _FakeMainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.settings = FakeSettings()
        self.game_manager = _FakeGameManager()
        self.accent_color = "#a1c9fd"
        self.background_color = "#111318"
        self.sync_calls = []
        self._at0m_key_syncs_running = set()
        self._update_all_running = False

    def sync_at0m_keys(self, appid):
        self.sync_calls.append(appid)

    def run_update_all_flow(self):
        pass

    def force_check_all_updates(self):
        pass

    def position_update_all_btn(self):
        pass

    def refresh_system_status(self):
        pass


class _FakeHistory:
    def __init__(self):
        self.entries = []

    def get_history(self):
        return list(self.entries)


def dashboard_scenarios(app):
    print("=== dashboard: pending-updates reconciliation ===")
    from ui.widgets.recent_activity_item import RecentActivityItemWidget
    from ui.widgets.simplified_terminal import SimplifiedTerminalWidget
    from utils.image_fetcher import ImageFetcher

    fake_history = _FakeHistory()
    missing_art = WORK_ROOT / "missing-art.jpg"
    main_window = _FakeMainWindow()
    main_window.resize(800, 400)

    patches = [
        mock.patch("utils.history_cache.get_history_cache", return_value=fake_history),
        mock.patch.object(ImageFetcher, "get_cache_path", return_value=missing_art),
        mock.patch.object(ImageFetcher, "start", lambda self: None),
        mock.patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False),
    ]
    for p in patches:
        p.start()
    try:
        terminal = SimplifiedTerminalWidget(main_window)
        terminal.resize(800, 400)
        terminal.show()
        app.processEvents()

        def upd(appid, name, **kw):
            game = {"appid": appid, "game_name": name, "update_status": "update_available"}
            game.update(kw)
            return game

        g1 = upd("111", "Alpha")
        g2 = upd("222", "Beta", is_atom=True)
        main_window.game_manager.games = [g1, g2]
        terminal._do_update_stats()
        app.processEvents()
        rows = layout_widgets(terminal.updates_scroll_layout)
        check([r.appid for r in rows] == ["111", "222"],
              f"dashboard: initial update rows in order ({[r.appid for r in rows]})")
        row111, row222 = rows
        row222.action_btn.click()
        check(main_window.sync_calls == ["222"],
              "dashboard: Sync Keys click targets the AT0-M row's AppID")

        # Reorder + rename + insert: survivors keep identity, order follows.
        g1["game_name"] = "Alpha Renamed"
        g3 = upd("333", "Gamma")
        main_window.game_manager.games = [g3, g1, g2]
        terminal._do_update_stats()
        app.processEvents()
        rows = layout_widgets(terminal.updates_scroll_layout)
        check([r.appid for r in rows] == ["333", "111", "222"],
              "dashboard: rows reordered to the new order")
        check(rows[1] is row111 and rows[1].lbl.text() == "Alpha Renamed",
              "dashboard: renamed row kept its widget and updated its label in place")
        check(rows[2] is row222, "dashboard: untouched row kept its widget")

        # Running state toggles in place on the same widget.
        main_window._at0m_key_syncs_running = {"222"}
        terminal._do_update_stats()
        check(layout_widgets(terminal.updates_scroll_layout)[2] is row222
              and row222.action_btn.text() == "Syncing…"
              and not row222.action_btn.isEnabled(),
              "dashboard: running state applied in place")
        main_window._at0m_key_syncs_running = set()
        terminal._do_update_stats()
        check(row222.action_btn.text() == "Sync Keys" and row222.action_btn.isEnabled(),
              "dashboard: running state cleared in place")
        main_window.sync_calls.clear()
        row222.action_btn.click()
        check(main_window.sync_calls == ["222"],
              "dashboard: Sync Keys still fires exactly once after refreshes")

        # Kind flip (AT0-M -> download): the badge/action chrome differs, so
        # the row is replaced rather than mutated into the wrong shape.
        g2.pop("is_atom")
        terminal._do_update_stats()
        app.processEvents()
        rows = layout_widgets(terminal.updates_scroll_layout)
        check(rows[2] is not row222 and rows[2].appid == "222" and rows[2].badge is None,
              "dashboard: kind flip replaces the row with the right chrome")
        pump_for(app, 0.2)
        check(sip.isdeleted(row222), "dashboard: replaced AT0-M row was deleted")
        row222_download = rows[2]

        # Removal: only the vanished row goes away.
        g2["is_atom"] = True
        main_window.game_manager.games = [g3, g1]
        terminal._do_update_stats()
        app.processEvents()
        rows = layout_widgets(terminal.updates_scroll_layout)
        check([r.appid for r in rows] == ["333", "111"] and rows[1] is row111,
              "dashboard: removal drops only the vanished row")
        pump_for(app, 0.2)
        check(sip.isdeleted(row222_download), "dashboard: removed row widget was deleted")

        # Empty state: one reusable placeholder label.
        main_window.game_manager.games = []
        terminal._do_update_stats()
        app.processEvents()
        ph_rows = layout_widgets(terminal.updates_scroll_layout)
        check(len(ph_rows) == 1 and isinstance(ph_rows[0], QLabel)
              and ph_rows[0].text() == "All games up-to-date",
              "dashboard: empty state shows the placeholder")
        placeholder = ph_rows[0]
        terminal._do_update_stats()
        check(layout_widgets(terminal.updates_scroll_layout)[0] is placeholder,
              "dashboard: empty placeholder identity stable across refreshes")

        print("=== dashboard: recent-activity reconciliation ===")
        now = time.time()

        def hist(appid, name, ts, **kw):
            entry = {
                "appid": appid,
                "game_name": name,
                "timestamp": ts,
                "success": True,
                "download_size": 1000,
                "total_size": 1000,
                "download_duration": 10,
                "avg_speed": 100.0,
                "ach_status": "Skipped",
                "steamless_status": "Skipped",
            }
            entry.update(kw)
            return entry

        e1 = hist("111", "Alpha", now - 300)
        e2 = hist("222", "Beta", now - 200)
        fake_history.entries = [e1, e2]
        terminal.update_history_display()
        app.processEvents()
        entries = [w for w in layout_widgets(terminal.history_scroll_layout)
                   if isinstance(w, RecentActivityItemWidget)]
        check([w.appid for w in entries] == ["111", "222"],
              "dashboard: history rows in order")
        w111, w222 = entries

        e3 = hist("333", "Gamma", now - 100)
        fake_history.entries = [e3, e1, e2]
        terminal.update_history_display()
        app.processEvents()
        entries = [w for w in layout_widgets(terminal.history_scroll_layout)
                   if isinstance(w, RecentActivityItemWidget)]
        check([w.appid for w in entries] == ["333", "111", "222"]
              and entries[1] is w111 and entries[2] is w222,
              "dashboard: prepending keeps surviving history widget identities")

        opened = []
        terminal._open_game_details = opened.append
        event = QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(5, 5), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        w111.mousePressEvent(event)
        check(opened == ["111"],
              "dashboard: history row click still opens the right AppID after reorder")

        e2b = dict(e2, ach_status="Generated")
        fake_history.entries = [e3, e1, e2b]
        terminal.update_history_display()
        app.processEvents()
        entries = [w for w in layout_widgets(terminal.history_scroll_layout)
                   if isinstance(w, RecentActivityItemWidget)]
        check(entries[1] is w111 and entries[2] is not w222,
              "dashboard: changed history entry rebuilt, unchanged entry kept")

        fake_history.entries = [e3, e2b]
        terminal.update_history_display()
        app.processEvents()
        entries = [w for w in layout_widgets(terminal.history_scroll_layout)
                   if isinstance(w, RecentActivityItemWidget)]
        check([w.appid for w in entries] == ["333", "222"],
              "dashboard: history removal drops only the vanished entry")
        pump_for(app, 0.2)
        check(sip.isdeleted(w111), "dashboard: removed history widget was deleted")

        fake_history.entries = []
        terminal.update_history_display()
        ph = layout_widgets(terminal.history_scroll_layout)
        check(len(ph) == 1 and isinstance(ph[0], QLabel)
              and ph[0].text() == "No recent installation activity",
              "dashboard: empty history shows the placeholder")
        terminal.update_history_display()
        check(layout_widgets(terminal.history_scroll_layout)[0] is ph[0],
              "dashboard: history placeholder identity stable across refreshes")

        terminal.close()
        terminal.deleteLater()
    finally:
        for p in patches:
            p.stop()
        main_window.close()
        main_window.deleteLater()
    pump_for(app, 0.3)


# ---------------------------------------------------------------------------
# SVG icon cache
# ---------------------------------------------------------------------------

def svg_scenarios(app):
    print("=== svg icon cache ===")
    import utils.color_utils as cu

    cu.clear_svg_icon_cache()
    svg_path = WORK_ROOT / "icon.svg"
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" '
        'viewBox="0 0 20 20"><rect width="20" height="20" fill="currentColor"/></svg>',
        encoding="utf-8",
    )

    def center_color(icon, size):
        pm = icon.pixmap(size, size)
        return pm.toImage().pixelColor(size // 2, size // 2)

    red1 = cu.make_svg_icon(str(svg_path), "#FF0000", size=20)
    red2 = cu.make_svg_icon(str(svg_path), "#ff0000", size=20)
    check(red1 is red2, "svg: identical request served from cache (same object)")
    check(center_color(red1, 20).red() == 255 and center_color(red1, 20).green() == 0,
          "svg: red theme colour rendered")

    blue = cu.make_svg_icon(str(svg_path), "#0000FF", size=20)
    check(blue is not red1 and center_color(blue, 20).blue() == 255,
          "svg: different theme colour is a different cache entry")
    small = cu.make_svg_icon(str(svg_path), "#FF0000", size=18)
    check(small.pixmap(18, 18).width() == 18 and small is not red1,
          "svg: different size is a different cache entry")

    for i in range(80):
        cu.make_svg_icon(str(svg_path), f"#{i:02x}0000", size=20)
    check(len(cu._SVG_ICON_CACHE) <= cu._SVG_ICON_CACHE_MAX,
          f"svg: cache bounded at {cu._SVG_ICON_CACHE_MAX} entries "
          f"(len={len(cu._SVG_ICON_CACHE)})")

    # Editing the file on disk must not serve the stale render.
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" '
        'viewBox="0 0 20 20"><rect width="20" height="10" fill="currentColor"/></svg>',
        encoding="utf-8",
    )
    st = svg_path.stat()
    os.utime(svg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    edited = cu.make_svg_icon(str(svg_path), "#FF0000", size=20)
    check(edited is not red1 and center_color(edited, 20).alpha() == 0,
          "svg: edited source file invalidates the cached icon (no stale render)")
    cu.clear_svg_icon_cache()


def main() -> int:
    app = QApplication.instance() or QApplication(["test_incremental_screens"])
    source_gates()
    library_scenarios(app)
    dashboard_scenarios(app)
    svg_scenarios(app)
    pump_for(app, 0.3)
    print()
    if _failures:
        print(f"FAILED ({len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL INCREMENTAL SCREEN TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
