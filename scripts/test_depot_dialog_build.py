#!/usr/bin/env python3
"""Construct DepotSelectionDialog for real and assert its widget tree is intact.

The 509-line __init__ was split into focused builder methods. This builds the
dialog headlessly and checks the result, so a builder that forgets to wire a
widget, or reorders one that depends on another, fails here instead of in the
AppImage.

Hermetic: QSettings is redirected to a temp dir, DatabaseManager is stubbed,
and depots are shaped so no background enrichment or network work starts.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_depot_dialog_build.py
"""
import os
import sys
import tempfile
import types
from pathlib import Path

# Redirect QSettings before Qt is imported so the test cannot touch real config.
_TMP = tempfile.mkdtemp(prefix="assella-dlgtest-")
os.environ["XDG_CONFIG_HOME"] = _TMP
os.environ["XDG_DATA_HOME"] = _TMP
os.environ["XDG_CACHE_HOME"] = _TMP

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond: bool, label: str) -> bool:
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return bool(cond)


def _stub_db_manager() -> None:
    """Replace DatabaseManager so enrichment preloading touches no real database."""
    if "managers.db_manager" in sys.modules:
        return

    class _Conn:
        def cursor(self):
            raise RuntimeError("stub")

    class _FakeDatabaseManager:
        def __init__(self, *a, **kw):
            self.conn = _Conn()

        def get_depot_enrichments(self, app_id):
            return {}

    mod = types.ModuleType("managers.db_manager")
    mod.DatabaseManager = _FakeDatabaseManager
    sys.modules["managers.db_manager"] = mod


def _stub_steam_libraries() -> None:
    """Make Steam library discovery deterministic.

    Without this the storage section reflects whatever Steam libraries the
    machine running the test happens to have, which differs between a laptop
    and a CI runner. One known-good path is reported so the storage branch is
    actually exercised rather than skipped.
    """
    try:
        import core.steam_helpers as sh
        import utils.paths as paths
    except Exception:
        return
    lib = Path(_TMP) / "SteamLibrary"
    lib.mkdir(parents=True, exist_ok=True)
    sh.get_steam_libraries = lambda: [str(lib)]
    sh.find_steam_install = lambda *a, **kw: str(lib)

    # is_valid_download_directory rejects anything under /tmp by design, so the
    # temp library just made needs that one predicate relaxed to be usable.
    _real_valid = paths.is_valid_download_directory
    paths.is_valid_download_directory = lambda p: (
        _real_valid(p) or (bool(p) and str(lib) in str(p))
    )


def make_depots(n: int) -> dict:
    """Plain depots that no visibility filter should ever remove."""
    return {
        str(1000 + i): {
            "name": f"Content {i}",
            "desc": "Game Content",
            "size": 1024 * (i + 1),
            "oslist": "all",
            "maxsize": 1024 * (i + 1),
        }
        for i in range(n)
    }


def find_buttons(widget, text: str) -> list:
    """Every button whose text contains `text`, searched depth-first."""
    from PyQt6.QtWidgets import QPushButton

    out, stack = [], [widget]
    while stack:
        w = stack.pop()
        if isinstance(w, QPushButton) and text.lower() in w.text().lower():
            out.append(w)
        stack.extend(w.children())
    return out


def main() -> int:
    # ------------------------------------------- offline platform rules (no Qt)
    print("\n=== depot platform detection (offline) ===")
    from utils.depot_platforms import (
        ALL_PLATFORMS,
        depot_matches_platform,
        is_steamdeck_depot,
        platforms_for_depot,
    )
    from ui.dialogs.depot_selection.rules import (
        _depot_is_android,
        _depot_is_macos,
        _depot_matches_platform,
        get_smart_default_depots,
    )

    _multi = {"oslist": "windows,linux"}
    check(platforms_for_depot(_multi) == ("windows", "linux"),
          "a multi-OS oslist names both platforms")
    check(depot_matches_platform(_multi, "windows") and depot_matches_platform(_multi, "linux")
          and not depot_matches_platform(_multi, "macos"),
          "a shared Win/Linux depot matches either, not macOS")
    check(not _depot_is_macos(_multi), "a Win/Linux depot is not macOS-only")

    _mac = {"oslist": "macosx"}
    check(platforms_for_depot(_mac) == ("macos",), "the macosx alias normalises to macos")
    check(_depot_is_macos(_mac) and not _depot_matches_platform(_mac, "windows")
          and not _depot_matches_platform(_mac, "linux"),
          "a mac-only depot matches no Windows/Linux preset")

    _winmac = {"oslist": "windows,macosx"}
    check(platforms_for_depot(_winmac) == ("windows", "macos")
          and not _depot_is_macos(_winmac)
          and depot_matches_platform(_winmac, "windows")
          and depot_matches_platform(_winmac, "macos")
          and not depot_matches_platform(_winmac, "linux"),
          "a Win+Mac depot stays visible/selectable for Windows, not macOS-only")

    _shared = {"oslist": "", "desc": "Shared Content"}
    check(platforms_for_depot(_shared) == ALL_PLATFORMS
          and depot_matches_platform(_shared, "android")
          and not _depot_is_macos(_shared),
          "an unmarked depot is shared and matches every platform")
    check(platforms_for_depot({"name": "Shared"}) == ALL_PLATFORMS,
          "a depot with no metadata at all is shared")
    check(platforms_for_depot({"oslist": "all"}) == ALL_PLATFORMS,
          "the 'all' oslist alias is shared")

    check(platforms_for_depot({"oslist": "", "desc": "[Windows] Desc Only"}) == ("windows",)
          and not depot_matches_platform({"oslist": "", "desc": "[Windows] Desc Only"}, "linux"),
          "a desc-only [Windows] depot is a Windows depot, not shared")
    check(platforms_for_depot({"desc": "", "name": "Linux Content"}) == ("linux",),
          "the name is a platform fallback when the oslist is silent")
    check(platforms_for_depot({"desc": "[Windows][Linux] Combined"}) == ("windows", "linux"),
          "combined bracket tags name both platforms")
    check(platforms_for_depot({"desc": "[Windows+Linux] Combined"}) == ("windows", "linux"),
          "a combined [Windows+Linux] tag names both platforms")

    _android = {"oslist": "android"}
    check(platforms_for_depot(_android) == ("android",) and _depot_is_android(_android)
          and not depot_matches_platform(_android, "windows"),
          "an Android-only depot is detected and matches no desktop preset")
    check(platforms_for_depot({"oslist": "ios"}) == ()
          and not depot_matches_platform({"oslist": "ios"}, "windows"),
          "an oslist naming only unknown platforms is truly unknown, not shared")

    check(platforms_for_depot({"steamdeck": True}) == ("linux",)
          and is_steamdeck_depot({"steamdeck": True}),
          "a Deck-only marker maps to Linux (SteamOS)")
    check(platforms_for_depot({"oslist": "windows", "steamdeck": True}) == ("windows",)
          and is_steamdeck_depot({"oslist": "windows", "steamdeck": True}),
          "a Deck-flagged Windows depot keeps its platform and its Deck mark")

    _smart = get_smart_default_depots(
        {
            "1": {"oslist": "windows", "desc": "Win content", "size": 1000},
            "2": {"oslist": "macosx", "desc": "Mac content", "size": 1000},
            "3": {"oslist": "", "desc": "Shared content", "size": 1000},
        },
        target_platform="windows",
    )
    check(set(_smart) == {"1", "3"},
          f"smart defaults keep Windows+shared and drop mac-only ({sorted(_smart)})")

    print("\n=== content grouping carries raw OS metadata (offline) ===")
    from ui.dialogs.depot_selection.content_groups import DepotRow as _SnapRow
    from ui.dialogs.depot_selection.content_groups import group_depots as _group_depots

    _grouped = _group_depots(
        [
            _SnapRow(row=0, depot_id="501", kind="hidden_depot", cfg="[macOS] [x64] [EN] Mac bin",
                     size_text="1 GB", platforms=("macos",), arch="x64", language="EN", steamdeck=True),
            _SnapRow(row=1, depot_id="502", kind="hidden_depot", cfg="[Windows] Win bin",
                     size_text="1 GB", platforms=("windows",)),
            _SnapRow(row=2, depot_id="503", kind="hidden_depot", cfg="[iOS] Other bin",
                     size_text="1 GB", platforms=()),
            _SnapRow(row=3, depot_id="504", cfg="Shared bin", size_text="1 GB", platforms=ALL_PLATFORMS),
        ],
        "400",
    )["400"]
    _by_id = {d.depot_id: d for d in _grouped.depots}
    check(_by_id["501"].tag == "macos" and _by_id["501"].platforms == ("macos",)
          and _by_id["501"].kind == "hidden_depot" and _by_id["501"].arch == "x64"
          and _by_id["501"].language == "EN" and _by_id["501"].steamdeck,
          "a hidden mac depot keeps its specific OS/arch/language/Deck metadata")
    check(_by_id["502"].tag == "windows",
          "a hidden Windows depot is tagged Windows, not other OS")
    check(_by_id["503"].tag == "other OS",
          "other OS is used only when the platform is truly unknown")
    check(_by_id["504"].tag == "" and _by_id["504"].platforms == ALL_PLATFORMS,
          "a normal shared depot carries no status tag and stays shared")

    from PyQt6.QtWidgets import QApplication, QLabel, QTableWidget

    app = QApplication.instance() or QApplication([])

    from ui.dialogs.depot_selection.dialog import DepotSelectionDialog
    from ui.dialogs.depot_selection.views import DepotHeaderView

    _stub_db_manager()
    _stub_steam_libraries()

    # ------------------------------------------------ multi-depot, full chrome
    print("\n=== multi-depot app builds its whole tree ===")
    depots = make_depots(5)
    dlg = DepotSelectionDialog(
        "2185060",
        "Two Point Museum",
        depots,
        header_url="",
        selected_depots=["1000", "1001"],
        show_storage=True,
        is_single_depot=False,
        branch="public",
        branches={"public": {}, "public_beta": {}},
        current_build_id="25799969",
    )

    check(isinstance(dlg.table_widget, QTableWidget), "table_widget created")
    check(dlg.table_widget.columnCount() == 3, "three columns")
    labels = [dlg.table_widget.horizontalHeaderItem(i).text()
              for i in range(dlg.table_widget.columnCount())]
    # Classic chrome labels the column; DepotHeaderView draws the select-all box.
    check(labels[0] == "Select", f"column 0 is the Select column ({labels[0]!r})")
    check(labels[1] == "Configuration", f"column 1 is Configuration ({labels[1]!r})")
    check(labels[2].startswith("Size"), f"column 2 is the size column ({labels[2]!r})")
    check(not getattr(dlg, "filter_chips", {}), "a normal install has no DLC filter chips")
    check(isinstance(dlg.header_view, DepotHeaderView), "custom header view installed")
    check(dlg.table_widget.rowCount() == 5, f"all 5 depots listed (got {dlg.table_widget.rowCount()})")

    # Browse Files has to name one depot, and it takes the first checked one.
    first_depot = dlg._first_checked_depot_id()
    check(first_depot in {"1000", "1001"},
          f"the first checked depot is the one Browse Files offers ({first_depot!r})")

    check(dlg.title_label is not None, "title label created")
    check("Two Point Museum" in dlg.title_label.text(), "game name on the title label")
    check(dlg.builds_btn is not None, "Build button created")
    check("25799969" in dlg.builds_btn.text(), "current build id on the Build button")

    check(bool(find_buttons(dlg, "Download") or find_buttons(dlg, "OK")), "Download button present")
    check(dlg.title_bar is not None and getattr(dlg.title_bar, "close_btn", None) is not None, "Titlebar close button present")

    check(dlg.title_bar is not None, "titlebar created")
    check(dlg.title_bar.parentWidget() is dlg, "titlebar is a dialog-parented overlay, not a layout strip")
    check(dlg.title_bar.title_label.isHidden(), "titlebar carries no visible title text (controls only)")
    check("Select Depots" not in dlg.windowTitle(),
          f"native window title is not the old strip text ({dlg.windowTitle()!r})")
    check(dlg.anchor_row == -1, "anchor_row initialised")

    # state that the builders depend on
    check(dlg._has_saved_selection is True, "preselected depots recorded as a saved selection")
    check(dlg._dlc_only_mode is False, "dlc_only_mode loaded as off")
    check(dlg._user_interacted is False, "user interaction flag starts False")
    check(dlg.current_build_id == "25799969", "current_build_id stored")
    check(dlg.selected_depots == ["1000", "1001"], "selected_depots stored")

    # accent colour resolution must survive the extraction
    from utils.color_utils import get_dark_container_color
    check(isinstance(dlg.accent_color, str) and dlg.accent_color.startswith("#"),
          f"accent colour resolved ({dlg.accent_color})")
    check(get_dark_container_color(dlg.accent_color).startswith("#"),
          "accent colour is parseable by color_utils")

    # the stylesheet that consumes the resolved RGB triple must still be applied
    sheet = dlg.table_widget.styleSheet()
    check("QTableWidget" in sheet, "table stylesheet applied")
    hexc = dlg.accent_color.lstrip("#")
    expected_rgb = f"{int(hexc[0:2], 16)}, {int(hexc[2:4], 16)}, {int(hexc[4:6], 16)}"
    check(expected_rgb in sheet,
          "table stylesheet used the RGB triple returned by _resolve_accent_colors")

    print("\n=== branch selector appears when the app has extra branches ===")
    combo = getattr(dlg, "branch_combo", None)
    check(combo is not None, "branch dropdown created for a multi-branch app")
    if combo is not None:
        items = [combo.itemText(i) for i in range(combo.count())]
        check("public" in items, "public branch offered")
        check("public_beta" in items, "beta branch offered")
        check(items[0] == "public", "public listed first")

    # ------------------------------------------------ single depot
    print("\n=== a single-depot app routes to the single-depot dialog ===")
    from ui.dialogs.single_depot_dialog import SingleDepotSelectionDialog

    dlg2 = DepotSelectionDialog(
        "730", "Single Game", make_depots(1),
        show_storage=True, is_single_depot=True,
        branch="public", branches={"public": {}},
    )
    check(isinstance(dlg2, SingleDepotSelectionDialog),
          "one depot and no missing depots selects the single-depot dialog")
    check(getattr(dlg2, "ok_btn", None) is not None
          and dlg2.ok_btn.text() == "Download"
          and dlg2.ok_btn.objectName() == "ok_button",
          "primary button present on the single-depot dialog with the default 'Download' label")
    dlg2.close()

    # A '&' operation label is escaped on the button only, never in titles.
    dlg2v = SingleDepotSelectionDialog(
        "730", "Verify Game", make_depots(1),
        show_storage=True, operation="verify",
    )
    check(dlg2v.ok_btn.text() == "Verify && Repair",
          f"single-depot OK button escapes '&' ({dlg2v.ok_btn.text()!r})")
    check("Verify & Repair" in dlg2v.windowTitle()
          and "Verify && Repair" not in dlg2v.windowTitle(),
          f"single-depot window title keeps single '&' ({dlg2v.windowTitle()!r})")
    dlg2v.close()

    # The multi-depot CTA escapes '&' from the first paint on.
    dlgv = DepotSelectionDialog(
        "2185060", "Verify Museum", make_depots(3),
        show_storage=False, is_single_depot=False,
        branch="public", branches={"public": {}}, operation="verify",
    )
    check((getattr(dlgv, "download_btn", None) is not None
           and dlgv.download_btn.text().startswith("Verify && Repair")),
          f"multi-depot CTA escapes '&' ({getattr(dlgv.download_btn, 'text', lambda: '?')()!r})")
    dlgv.close()

    # a missing Hubcap depot must keep the full dialog even for one depot
    dlg2b = DepotSelectionDialog(
        "730", "Single Game", make_depots(1),
        missing_hubcap_depots={"1000": "no key"},
        show_storage=True, is_single_depot=True,
        branch="public", branches={"public": {}},
    )
    check(isinstance(dlg2b, DepotSelectionDialog),
          "a missing depot keeps the full dialog so the user can see it")
    dlg2b.close()

    # ------------------------------------------------ storage hidden
    print("\n=== show_storage=False omits the storage picker ===")
    dlg3 = DepotSelectionDialog(
        "400", "No Storage", make_depots(3),
        show_storage=False, is_single_depot=False,
        branch="public", branches={"public": {}},
    )
    check(dlg3.table_widget.rowCount() == 3, "depots listed with storage hidden")
    # The storage widgets are only built when show_storage is set, and the rest
    # of the class guards on show_storage/hasattr accordingly.
    check(not hasattr(dlg3, "_storage_buttons"), "no storage buttons built when storage is hidden")
    check(dlg3.get_selected_storage() is None, "no storage path selected when storage is hidden")
    check(bool(find_buttons(dlg3, "Download") or find_buttons(dlg3, "OK")), "Download button still present")
    dlg3.close()

    # ------------------------------------------------ storage shown
    print("\n=== show_storage=True adds the storage picker ===")
    dlg4 = DepotSelectionDialog(
        "500", "With Storage", make_depots(3),
        show_storage=True, is_single_depot=False,
        library_path="/tmp/assella-test-library",
        branch="public", branches={"public": {}},
    )
    check(isinstance(dlg4._storage_buttons, dict), "storage button map built")
    check(len(dlg4._storage_buttons) >= 1, "at least one storage button offered")
    check(str(Path(_TMP) / "SteamLibrary") in dlg4._storage_paths,
          f"the stubbed library is listed ({dlg4._storage_paths})")
    check(dlg4._more_storage_combo is None or dlg4._more_storage_combo.count() >= 1,
          "More Drives combo either absent or populated")
    check(dlg4.preferred_library_path == "/tmp/assella-test-library",
          "preferred library path stored")
    check(isinstance(dlg4.get_selected_storage(), (str, type(None))),
          "get_selected_storage returns a path or None")
    dlg4.close()

    # ------------------------------------------------ missing hubcap depots
    print("\n=== missing Hubcap depots surface a banner ===")
    dlg5 = DepotSelectionDialog(
        "2185060", "Two Point Museum", make_depots(5),
        missing_hubcap_depots={"1004": "no key"},
        missing_depots_info={"1004": {"name": "Missing DLC"}},
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}},
    )
    check(dlg5.missing_hubcap_depots == ["1004"], "missing depot ids recorded as a list")
    check(dlg5.missing_depots_info.get("1004", {}).get("name") == "Missing DLC",
          "supplied missing depot metadata preserved")
    check(dlg5.table_widget.rowCount() == 6,
          f"the missing depot is listed too (got {dlg5.table_widget.rowCount()} rows)")

    # A missing depot has no manifest to dump, so it must never be the depot
    # Browse Files offers, even if something ticks its box.
    from PyQt6.QtCore import Qt
    table = dlg5.table_widget
    missing_rows = [i for i in range(table.rowCount())
                    if table.item(i, 0).data(Qt.ItemDataRole.UserRole + 2) == "missing"]
    check(len(missing_rows) == 1, "the missing depot carries the 'missing' role")
    table.item(missing_rows[0], 0).setCheckState(Qt.CheckState.Checked)
    offered = dlg5._first_checked_depot_id()
    check(offered != "1004",
          f"a ticked missing depot is not offered to Browse Files ({offered!r})")

    # ------------------------------------------- the select-all click toggles
    print("\n=== the select-all header click toggles both ways ===")
    # Regression: the handler counted every non-expander row as selectable while
    # the ticking skipped 'missing' and hidden rows, so "everything is chosen"
    # was unreachable as soon as a missing depot was listed - the click re-ticked
    # forever and could never clear the table.

    def selectable_states():
        return [
            table.item(i, 0).checkState() == Qt.CheckState.Checked
            for i in range(table.rowCount())
            if table.item(i, 0).data(Qt.ItemDataRole.UserRole + 2) not in ("missing", "expander")
            and not table.isRowHidden(i)
        ]

    # The missing depot's box is unticked here, which is what the table shows in
    # practice - and it is that unticked row the old handler counted, so a
    # checked one would have hidden the bug.
    table.item(missing_rows[0], 0).setCheckState(Qt.CheckState.Unchecked)
    dlg5._toggle_all_checkboxes(check=False)
    check(not any(selectable_states()), "starts from nothing ticked")
    dlg5._on_header_section_clicked(0)
    first = selectable_states()
    check(bool(first) and all(first), "the first click ticks every selectable depot")
    dlg5._on_header_section_clicked(0)
    check(not any(selectable_states()),
          "a second click clears them - the unticked missing depot no longer blocks it")
    check(table.item(missing_rows[0], 0).checkState() == Qt.CheckState.Unchecked,
          "the missing depot's own box is never touched")
    dlg5.close()

    # ------------------------------------------- missing depots, no metadata
    print("\n=== missing depots without metadata must not crash ===")
    # Regression: missing_depots_info used to be aliased to missing_hubcap_depots,
    # whose values are reason strings. Every consumer calls .get() on them, so
    # the dialog died with AttributeError on the first row.
    dlg6 = DepotSelectionDialog(
        "2185060", "Two Point Museum", make_depots(5),
        missing_hubcap_depots={"1004": "no key"},
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}},
    )
    check("1004" in dlg6.missing_depots_info, "missing depot has a metadata entry")
    check(all(isinstance(v, dict) for v in dlg6.missing_depots_info.values()),
          "every missing_depots_info value is a dict, never a reason string")
    check(dlg6.table_widget.rowCount() == 6, "missing depot still rendered")
    dlg6.close()

    # ----------------------------- hostile input: dict values that are not dicts
    print("\n=== non-dict metadata is normalised rather than trusted ===")
    dlg7 = DepotSelectionDialog(
        "2185060", "Two Point Museum", make_depots(5),
        missing_hubcap_depots={"1004": "no key"},
        missing_depots_info={"1004": "also a string"},
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}},
    )
    check(all(isinstance(v, dict) for v in dlg7.missing_depots_info.values()),
          "string metadata coerced to a dict")
    # ----------------------------- dynamic thumbnail accent applied to controls
    print("\n=== dynamic thumbnail accent applied to controls ===")
    from PyQt6.QtGui import QColor
    initial_accent = (dlg.accent_color or "#a1c9fd").lower()
    check(initial_accent in dlg.download_btn.styleSheet().lower(),
          "Download button retains initial accent color")
    check(initial_accent in dlg.table_widget.styleSheet().lower(),
          "Table widget retains initial accent color")

    from utils.settings import get_settings
    get_settings().setValue("enable_adaptive_game_theming", True)
    test_color = QColor(60, 120, 240)
    dlg._apply_dynamic_theme(test_color)
    check(dlg._ambient_color == test_color,
          "_apply_dynamic_theme sets _ambient_color for background")
    check(test_color.name().lower() in dlg.download_btn.styleSheet().lower(),
          "Download button updates to dynamic thumbnail accent color after ambient color update")
    check(test_color.name().lower() in dlg.table_widget.styleSheet().lower(),
          "Table widget updates to dynamic thumbnail accent color after ambient color update")

    dlg.close()
    app.processEvents()

    # ------------------------------------------------ content-grouped view
    print("\n=== content view builds the redesigned shell ===")
    from ui.dialogs.depot_selection.content_dialog import ContentDepotSelectionDialog
    from utils.color_utils import get_contrast_ratio

    cd = ContentDepotSelectionDialog(
        "2185060", "Two Point Museum", make_depots(4),
        header_url="",
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}, "public_beta": {}},
        current_build_id="25799969", require_proxy=True,
    )
    cd.show()
    app.processEvents()

    check(getattr(cd, "_shell", None) is not None, "content shell built")
    check(getattr(cd, "_aside", None) is not None, "summary panel built")
    check(getattr(cd, "_summary", None) is not None, "live size label exists")
    check(cd._aside.isAncestorOf(cd.download_btn), "primary CTA lives in the summary panel")
    check(cd.branch_combo is not None and cd._aside.isAncestorOf(cd.branch_combo),
          "branch control lives in the summary panel")

    # base depots are individual rows, each with its own checkbox
    base = cd._groups.get(str(cd.app_id))
    check(base is not None and len(base.depots) == 4, "base depots grouped")
    depot_boxes = [_key for kind, _key in cd._row_checkboxes if kind == "depot"]
    check(len(depot_boxes) == 4, f"one checkbox per base depot ({len(depot_boxes)})")

    # Advanced toggle is outside the stack, so the raw page is never a dead end
    check(cd._advanced_btn is not None, "advanced raw-list toggle exists")
    check(not cd._content_stack.isAncestorOf(cd._advanced_btn),
          "advanced toggle stays reachable outside the stack")
    cd._advanced_btn.setChecked(True)
    check(cd._content_stack.currentIndex() == 1, "advanced toggle shows the raw depot list")
    check("Back to content" in cd._advanced_btn.text(), "advanced toggle offers a way back")
    cd._advanced_btn.setChecked(False)
    check(cd._content_stack.currentIndex() == 0, "advanced toggle returns to content groups")

    # selection semantics unchanged: a row tick goes through the depot table
    dep = base.depots[0]
    before_ids = set(cd.get_selected_depots())
    before_size = cd._summary.text()
    cd._click_depot_row(dep.row)
    cd._refresh_view()
    after_ids = set(cd.get_selected_depots())
    check((str(dep.depot_id) in before_ids) != (str(dep.depot_id) in after_ids),
          "a content-row tick toggles the real depot selection")
    check(cd._summary.text() != before_size, "the summary size follows the selection")
    check(any(cd._summary.text() and ch.isdigit() for ch in cd._summary.text()),
          f"summary shows a live size ({cd._summary.text()!r})")

    # compact 800x560 stays readable and keeps the aside in its width band
    cd.resize(800, 560)
    app.processEvents()
    check(272 <= cd._aside.width() <= 340, f"aside width in band at 800x560 ({cd._aside.width()})")
    check(cd._group_list.width() >= 240, f"content list keeps a usable width ({cd._group_list.width()})")
    check(cd.height() >= 520, f"compact layout keeps its height ({cd.height()})")

    # Panel rhythm: uniform 36px interactive heights, equal inner widths,
    # drive combo elides middle with the full text on its tooltip.
    check(cd._drive_combo.height() == 36,
          f"drive combo height unified ({cd._drive_combo.height()})")
    check(cd.download_btn.height() == 40,
          f"CTA keeps its taller-by-design height ({cd.download_btn.height()})")
    check(cd.branch_combo.height() == 36,
          f"branch combo height unified ({cd.branch_combo.height()})")
    check(cd._drive_combo.width() == cd.download_btn.width(),
          f"panel controls share inner width ({cd._drive_combo.width()} vs {cd.download_btn.width()})")
    check(cd.branch_combo.width() == cd.download_btn.width(),
          f"branch control shares inner width ({cd.branch_combo.width()} vs {cd.download_btn.width()})")
    from PyQt6.QtCore import Qt as _Qt

    check(cd._drive_combo._elide_mode == _Qt.TextElideMode.ElideMiddle,
          "drive combo elides from the middle")
    check(bool(cd._drive_combo.toolTip()), "drive combo tooltip carries the full text")

    # headless hero + overlay: wide banner on top, controls over its
    # top-right, title block and pills below it, no visible title strip.
    from PyQt6.QtCore import QPoint as _QPoint

    def _cd_pos(w):
        return w.mapTo(cd, _QPoint(0, 0))

    _hero = cd.header_label
    _hero_bottom = _cd_pos(_hero).y() + _hero.height()
    check(120 <= _hero.height() <= 150, f"hero banner height in band ({_hero.height()})")
    check(_hero.width() >= int(cd.width() * 0.9),
          f"hero spans the dialog width ({_hero.width()} vs {cd.width()})")
    _bar = cd.title_bar
    check(_cd_pos(_bar).y() >= 0 and _cd_pos(_bar).y() + _bar.height() <= _hero_bottom,
          "overlay controls sit over the hero")
    check(_cd_pos(_bar).x() + _bar.width() >= cd.width() - 12,
          f"overlay controls hug the top-right ({_cd_pos(_bar).x()}+{_bar.width()} vs {cd.width()})")
    check(not _bar.title_label.isVisible() and _bar.close_btn.isVisible(),
          "overlay shows controls only, no title text")
    check(not any("Select Depots" in w.text() for w in cd.findChildren(QLabel) if w.isVisible()),
          "no visible 'Select Depots to ...' text anywhere")
    check(_cd_pos(cd._game_name_label).y() >= _hero_bottom - 1
          and "Two Point Museum" in cd._game_name_label.text(),
          "game name sits in the title block below the hero")
    check(_cd_pos(cd.builds_btn).y() >= _hero_bottom - 1,
          "build pill sits below the hero")
    check(_cd_pos(next(iter(cd._platform_buttons.values()))).y() >= _hero_bottom - 1,
          "platform pills sit below the hero")

    # light and dark canvases both resolve readable ink
    for bg in ("#111318", "#f3f4f8"):
        cd.background_color = bg
        cd._cs_apply_theme()
        cd._refresh_view()
        app.processEvents()
        t = cd._cs_theme_tokens
        check(t["surface"].lower() == bg.lower(), f"surface token follows the canvas ({bg})")
        check(get_contrast_ratio(t["ink"], bg) >= 4.5,
              f"ink stays readable on {bg} ({t['ink']})")

    # ------------------------------------------- add-ons stay their own group
    print("\n=== content view separates the base game from add-ons ===")
    from unittest.mock import patch

    addon_depots = {
        "880001": {"name": "Base Content", "desc": "Game Content", "size": 2_000_000, "oslist": "windows"},
        "880002": {"name": "Add-on Pack", "desc": "Bonus Content",
                   "dlcappid": "880010", "size": 3_000_000, "oslist": "windows"},
    }
    with patch("core.steam_helpers.get_owned_steam_appids", return_value=set()), \
         patch("utils.dlc_helpers.get_owned_dlcs_from_steam", return_value=set()):
        cd2 = ContentDepotSelectionDialog(
            "880000", "Addon Game", addon_depots,
            dlc_catalog={"880010": "Add-on Pack"},
            show_storage=True, is_single_depot=False,
            branch="public", branches={"public": {}}, require_proxy=True,
        )
    cd2.show()
    app.processEvents()

    check(("group", "880010") in cd2._row_checkboxes, "add-on group row rendered")
    check(cd2._select_all_btn is not None, "add-on section offers Select all")
    check(cd2._filter_edit.isHidden() and not cd2._cs_filter_useful(),
          "a single add-on group gets no filter field")
    check(cd._filter_edit.isHidden() and not cd._cs_filter_useful(),
          "no add-on groups gets no filter field either")
    _labels = [w.text() for w in cd2._group_list.findChildren(QLabel)]
    check(not any("DLC" in t and t.strip().endswith("(1)") for t in _labels),
          "a single add-on category has no redundant DLC subheading")

    dlc_ids = {d.depot_id for d in cd2._groups["880010"].depots}
    base_checked = {d.depot_id for d in cd2._groups["880000"].depots if d.checked}
    before_addon = dlc_ids & set(cd2.get_selected_depots())
    cd2._toggle_group("880010")
    cd2._refresh_view()
    check((dlc_ids & set(cd2.get_selected_depots())) != before_addon,
          "add-on group tick flips its depots")
    check({d.depot_id for d in cd2._groups["880000"].depots if d.checked} == base_checked,
          "ticking an add-on leaves the base game alone")
    cd2._toggle_group("880010")
    cd2._refresh_view()
    check((dlc_ids & set(cd2.get_selected_depots())) == before_addon,
          "a second click restores the add-on")

    # The filter only earns its space at five actual add-on groups: four
    # groups show every row with no field, five bring the field in.
    print("\n=== content view filter appears at five add-on groups, not four ===")

    def _addon_game(n_packs: int, soundtrack: bool = False):
        depots = {"880001": {"name": "Base Content", "desc": "Game Content",
                             "size": 2_000_000, "oslist": "windows"}}
        catalog = {}
        pack_names = ("Alpha Pack", "Bravo Pack", "Charlie Pack", "Delta Pack")
        for i in range(n_packs):
            dlc_id = f"8800{(i + 1) * 10}"
            depots[f"88010{i}"] = {"name": f"{pack_names[i]} Content", "desc": "Bonus Content",
                                   "dlcappid": dlc_id, "size": 1_000_000, "oslist": "windows"}
            catalog[dlc_id] = pack_names[i]
        if soundtrack:
            depots["880105"] = {"name": "Score Content", "desc": "Bonus Content",
                                "dlcappid": "880050", "size": 1_000_000, "oslist": "windows"}
            catalog["880050"] = "Original Score"
        return depots, catalog

    def _addon_group_count(dlg) -> int:
        return sum(1 for k, g in dlg._groups.items() if k != str(dlg.app_id) and g.depots)

    _depots4, _catalog4 = _addon_game(4)
    with patch("core.steam_helpers.get_owned_steam_appids", return_value=set()), \
         patch("utils.dlc_helpers.get_owned_dlcs_from_steam", return_value=set()):
        cd_filter4 = ContentDepotSelectionDialog(
            "880000", "Addon Game", _depots4,
            dlc_catalog=_catalog4,
            show_storage=True, is_single_depot=False,
            branch="public", branches={"public": {}}, require_proxy=True,
        )
    cd_filter4.show()
    cd_filter4.resize(800, 560)
    app.processEvents()
    cd_filter4._refresh_view()
    app.processEvents()
    check(_addon_group_count(cd_filter4) == 4,
          f"the four-pack fixture really has four add-on groups ({_addon_group_count(cd_filter4)})")
    check(cd_filter4._filter_edit.isHidden() and not cd_filter4._cs_filter_useful(),
          "four add-on groups get no filter field")
    check(sum(1 for kind, _k in cd_filter4._row_checkboxes if kind == "group") == 4,
          "all four add-on groups are listed without a filter")
    cd_filter4._refresh_timer.stop()
    cd_filter4.close()

    _depots5, _catalog5 = _addon_game(4, soundtrack=True)
    with patch("core.steam_helpers.get_owned_steam_appids", return_value=set()), \
         patch("utils.dlc_helpers.get_owned_dlcs_from_steam", return_value=set()):
        cd5 = ContentDepotSelectionDialog(
            "880000", "Addon Game", _depots5,
            dlc_catalog=_catalog5,
            show_storage=True, is_single_depot=False,
            branch="public", branches={"public": {}}, require_proxy=True,
        )
    cd5.show()
    cd5.resize(800, 560)
    app.processEvents()
    cd5._refresh_view()
    app.processEvents()
    check(_addon_group_count(cd5) == 5,
          f"the five-group fixture really has five add-on groups ({_addon_group_count(cd5)})")
    check(not cd5._filter_edit.isHidden() and cd5._cs_filter_useful(),
          "the filter is offered at five add-on groups")
    check(cd5._group_list.isAncestorOf(cd5._filter_edit), "the filter sits in the add-ons heading")
    check(cd5._filter_edit.width() >= cd5._group_list.viewport().width() - 24,
          f"the filter field is full-width ({cd5._filter_edit.width()})")
    _labels5 = [w.text() for w in cd5._group_list.findChildren(QLabel)]
    check(any("DLC" in t and t.strip().endswith("(4)") for t in _labels5)
          and any("Soundtracks" in t and t.strip().endswith("(1)") for t in _labels5),
          "several add-on categories keep their subheadings")
    cd5._filter_edit.setFocus()
    app.processEvents()
    cd5._filter_edit.setText("Score")
    cd5._refresh_view()
    app.processEvents()
    check(cd5._filter_edit.hasFocus(), "the filter keeps focus across a rebuild while typing")
    check(cd5._filter_edit.cursorPosition() == 5 and cd5._filter_edit.text() == "Score",
          "the filter keeps its caret and text while typing")
    check(("group", "880050") in cd5._row_checkboxes and ("group", "880010") not in cd5._row_checkboxes,
          "the add-on filter hides non-matching groups")
    cd5._filter_edit.setText("")
    cd5._refresh_view()
    app.processEvents()
    check(("group", "880010") in cd5._row_checkboxes, "clearing the add-on filter restores groups")
    cd5._refresh_timer.stop()
    cd5.close()

    cd2.resize(800, 560)
    app.processEvents()

    # opt-in screenshots for visual review
    out_dir = os.environ.get("DEPOT_SCREEN_DIR")
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)

        def grab(name):
            pixmap = cd2.grab()
            check(not pixmap.isNull() and pixmap.save(str(out / name)), f"screenshot saved: {name}")

        from ui.theme import apply_palette
        apply_palette(app, "#a1c9fd", "#111318")
        cd2.background_color = "#111318"
        cd2._cs_apply_theme()
        cd2._refresh_view()
        app.processEvents()
        grab("depot_content_dark.png")

        cd2._advanced_btn.setChecked(True)
        app.processEvents()
        grab("depot_content_advanced.png")
        cd2._advanced_btn.setChecked(False)
        app.processEvents()

        apply_palette(app, "#2858b8", "#f3f4f8")
        cd2.background_color = "#f3f4f8"
        cd2._cs_apply_theme()
        cd2._refresh_view()
        app.processEvents()
        grab("depot_content_light.png")
    else:
        print("  [skip] DEPOT_SCREEN_DIR not set")

    # ------------------------------------------- platform presets (modern only)
    print("\n=== content view platform group sits below the header ===")
    from PyQt6.QtCore import QPoint

    check(list(cd._platform_buttons) == ["windows"],
          f"an all-OS depot set offers only the Windows pill ({list(cd._platform_buttons)})")

    from utils.settings import get_settings as _platform_settings

    def _platform_depots():
        return {
            "770001": {"name": "Windows Content", "desc": "[Windows] Windows Content",
                       "size": 2_000_000, "oslist": "windows"},
            "770002": {"name": "Linux Content", "desc": "[Linux] Linux Content",
                       "size": 2_000_000, "oslist": "linux"},
            "770003": {"name": "macOS Content", "desc": "[macOS] macOS Content",
                       "size": 2_000_000, "oslist": "macosx"},
            "770004": {"name": "Android Content", "desc": "[Android] Android Content",
                       "size": 2_000_000, "oslist": "android"},
            "770005": {"name": "Shared Content", "desc": "Shared Content",
                       "size": 1_000_000, "oslist": ""},
            "770006": {"name": "Win Mac Content", "desc": "Win Mac Content",
                       "size": 2_000_000, "oslist": "windows,macosx"},
            "770007": {"name": "Mac Add-on Content", "desc": "[macOS] Mac Add-on Content",
                       "dlcappid": "770020", "size": 2_000_000, "oslist": "macosx"},
            "770008": {"name": "macOS Soundtrack", "desc": "[macOS] Soundtrack",
                       "size": 1_000_000, "oslist": "macosx"},
            "770010": {"name": "Desc Only Content", "desc": "[Windows] Desc Only Content",
                       "size": 2_000_000, "oslist": ""},
        }

    _ps = _platform_settings()
    for _k in ("hide_macos_depots", "hide_android_depots", "hide_linux_depots", "hide_windows_depots"):
        _ps.setValue(_k, False)

    cd3 = ContentDepotSelectionDialog(
        "770000", "Platform Game", _platform_depots(),
        dlc_catalog={"770020": "Mac Add-on"},
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd3.show()
    cd3.resize(800, 560)
    app.processEvents()
    cd3._refresh_view()
    app.processEvents()

    check(list(cd3._platform_buttons) == ["windows", "linux", "macos", "android"],
          f"platform pills only where available ({list(cd3._platform_buttons)})")
    check(cd3._platform_buttons["macos"].text() == "macOS", "macOS pill is labelled macOS")

    def _dlg_pos(w):
        return w.mapTo(cd3, QPoint(0, 0))

    _win_btn, _aside = cd3._platform_buttons["windows"], cd3._aside
    _plat_btns = list(cd3._platform_buttons.values())
    check(all(_dlg_pos(b).y() == _dlg_pos(_win_btn).y() for b in _plat_btns)
          and all(_dlg_pos(b).x() - (_dlg_pos(p).x() + p.width()) >= 6
                  for p, b in zip(_plat_btns, _plat_btns[1:])),
          "platform presets are separate buttons with gaps, not a joined track")
    _ancestors, _node = [], _win_btn.parentWidget()
    while _node is not None:
        _ancestors.append(_node.objectName())
        _node = _node.parentWidget()
    check("csSeg" not in _ancestors and "csSeg" not in cd3._shell.styleSheet(),
          "no shared platform track wraps the buttons")
    check(all(b.width() >= b.fontMetrics().horizontalAdvance(b.text()) + 32 for b in _plat_btns),
          "every platform button is wide enough for its label (Windows included, no clipping)")
    check(_dlg_pos(_win_btn).x() <= _dlg_pos(cd3._group_list).x() + 2,
          "platform buttons are left-aligned, not centred")
    check(abs(_dlg_pos(_win_btn).y() - _dlg_pos(_aside).y()) <= 2,
          "platform buttons top aligns with the summary panel")
    check(not cd3._cs_depot_matches_platform({"oslist": "", "desc": "[Windows] Desc Only"}, "macos")
          and cd3._cs_depot_matches_platform({"oslist": "", "desc": "[Windows] Desc Only"}, "windows"),
          "a desc-only [Windows] depot is not treated as shared")
    check(cd3._cs_depot_matches_platform({"oslist": "", "desc": "Shared Content"}, "android"),
          "a depot naming no platform stays shared")
    check(_dlg_pos(_win_btn).y() + _win_btn.height() <= _dlg_pos(cd3._group_list).y() + 1,
          "platform buttons sit above the Base game list")
    check(_dlg_pos(_win_btn).y() >= _dlg_pos(cd3.header_label).y() + cd3.header_label.height() - 1,
          "platform buttons sit below the hero banner")
    check(_dlg_pos(cd3.title_bar).y() + cd3.title_bar.height()
          <= _dlg_pos(cd3.header_label).y() + cd3.header_label.height()
          and _dlg_pos(cd3.title_bar).x() + cd3.title_bar.width() >= cd3.width() - 12,
          "overlay controls sit over the hero top-right")
    check(_dlg_pos(cd3.builds_btn).y() + cd3.builds_btn.height() <= _dlg_pos(_win_btn).y() + 1,
          "build/edition pills stay in the header, above the platform buttons")
    check(not cd3._content_stack.isAncestorOf(cd3._advanced_btn),
          "Advanced toggle stays outside the stack with the platform buttons visible")

    # Summary panel runs down beside the footer: its CTA and the Advanced
    # button share a bottom edge, and the download block sits low and tight.
    _aside_bottom = _dlg_pos(_aside).y() + _aside.height()
    _adv_bottom = _dlg_pos(cd3._advanced_btn).y() + cd3._advanced_btn.height()
    _cta_bottom = _dlg_pos(cd3.download_btn).y() + cd3.download_btn.height()
    check(abs(_cta_bottom - _adv_bottom) <= 3,
          f"CTA bottom aligns with the Advanced footer ({_cta_bottom} vs {_adv_bottom})")
    check(abs(_aside_bottom - _adv_bottom - 16) <= 3,
          f"panel bottom runs to the footer row, not above it ({_aside_bottom} vs {_adv_bottom})")
    check(_dlg_pos(cd3._summary_heading).y() > _dlg_pos(_aside).y() + 40,
          "the Your download block sits low in the panel")
    _controls_gap = _dlg_pos(cd3.download_btn).y() - (
        _dlg_pos(cd3._drive_combo).y() + cd3._drive_combo.height())
    check(0 <= _controls_gap <= 16,
          f"no giant gap between the controls and the CTA ({_controls_gap}px)")

    def _click_platform(name):
        cd3._platform_buttons[name].click()
        cd3._refresh_view()
        app.processEvents()
        return {str(x) for x in cd3.get_selected_depots()}

    def _content_depot_ids():
        return {str(k) for kind, k in cd3._row_checkboxes if kind == "depot"}

    sel = _click_platform("windows")
    check({"770001", "770005", "770006"} <= sel and not sel & {"770002", "770003", "770004"},
          f"windows preset keeps windows+shared only ({sorted(sel)})")
    check(cd3._platform_buttons["windows"].isChecked()
          and not cd3._platform_buttons["macos"].isChecked(),
          "the active platform pill is highlighted")
    check(_content_depot_ids() == {"770001", "770005", "770006", "770010"},
          f"windows preset content shows windows+shared rows only ({sorted(_content_depot_ids())})")

    sel = _click_platform("linux")
    check({"770002", "770005"} <= sel and not sel & {"770001", "770003", "770004", "770006"},
          f"linux preset keeps linux+shared only ({sorted(sel)})")
    check(_content_depot_ids() == {"770002", "770005"},
          f"linux preset content shows linux+shared rows only ({sorted(_content_depot_ids())})")
    cd3._advanced_btn.setChecked(True)
    app.processEvents()
    _adv_ids = {str(cd3._depot_table.item(r, 0).text()) for r in range(cd3._depot_table.rowCount())}
    check({"770001", "770003", "770004", "770006", "770010"} <= _adv_ids,
          "Advanced still lists every row the linux preset filtered from the content page")
    cd3._advanced_btn.setChecked(False)
    app.processEvents()

    _screen_dir = os.environ.get("DEPOT_SCREEN_DIR")
    if _screen_dir:
        _out = Path(_screen_dir)
        _out.mkdir(parents=True, exist_ok=True)
        from ui.theme import apply_palette as _apply_palette

        _apply_palette(app, "#a1c9fd", "#111318")
        cd3.background_color = "#111318"
        cd3._cs_apply_theme()
        cd3._refresh_view()
        cd3.resize(800, 560)
        app.processEvents()
        check(cd3._platform_buttons["linux"].isChecked(), "linux pill highlighted for the platform capture")
        _pix = cd3.grab()
        check(not _pix.isNull() and _pix.save(str(_out / "depot_content_platforms.png")),
              "screenshot saved: depot_content_platforms.png")
    else:
        print("  [skip] DEPOT_SCREEN_DIR not set")

    # Switching presets restores the newly matching rows (and re-filters).
    sel = _click_platform("windows")
    check(_content_depot_ids() == {"770001", "770005", "770006", "770010"},
          f"switching back to windows restores its content rows ({sorted(_content_depot_ids())})")
    sel = _click_platform("linux")
    check(_content_depot_ids() == {"770002", "770005"},
          f"switching back to linux re-filters the content rows ({sorted(_content_depot_ids())})")

    sel = _click_platform("macos")
    check({"770003", "770005", "770006"} <= sel
          and not sel & {"770001", "770002", "770004", "770007", "770008", "770010"},
          f"macOS preset: visible matching + shared only (no desc-only/bonus/unselected add-on) ({sorted(sel)})")

    sel = _click_platform("android")
    check({"770004", "770005"} <= sel
          and not sel & {"770001", "770002", "770003", "770006", "770007", "770008", "770010"},
          f"android preset selects matching visible rows + shared ({sorted(sel)})")

    # The highlight follows the actual selection (edition-style applies too).
    cd3._apply_depot_checks({"770001", "770005", "770006", "770010"})
    cd3._refresh_view()
    app.processEvents()
    check(cd3._platform_buttons["windows"].isChecked()
          and not cd3._platform_buttons["android"].isChecked(),
          "the highlighted pill follows an edition-style selection change")
    cd3._apply_depot_checks({"770001"})
    cd3._refresh_view()
    app.processEvents()
    check(not any(b.isChecked() for b in cd3._platform_buttons.values()),
          "a selection matching no preset highlights no pill")

    # A locked (Steam-owned) macOS depot is neither prompted for nor ticked.
    _table = cd3.table_widget
    _mac_row = next(i for i in range(_table.rowCount())
                    if str(_table.item(i, 0).data(Qt.ItemDataRole.UserRole)) == "770003")
    _table.item(_mac_row, 0).setData(Qt.ItemDataRole.UserRole + 25, 1)
    _table.item(_mac_row, 0).setCheckState(Qt.CheckState.Unchecked)
    cd3._refresh_view()
    sel = _click_platform("macos")
    check("770003" not in sel and "770006" in sel,
          "a locked macOS depot stays unticked while unlocked ones apply")

    # A hidden (expander) row never matches the macOS/Android wanted set.
    _winmac_row = next(i for i in range(_table.rowCount())
                       if str(_table.item(i, 0).data(Qt.ItemDataRole.UserRole)) == "770006")
    _table.item(_winmac_row, 0).setData(Qt.ItemDataRole.UserRole + 2, "hidden_depot")
    cd3._refresh_view()
    _wanted = cd3._cs_platform_wanted("macos")
    check("770006" not in _wanted and "770005" in _wanted,
          "hidden rows are excluded from the macOS wanted set")

    # Ticking a row by hand clears the preset highlight.
    _shared = next(d for d in cd3._groups["770000"].depots if d.depot_id == "770005")
    cd3._click_depot_row(_shared.row)
    cd3._refresh_view()
    app.processEvents()
    check(not any(b.isChecked() for b in cd3._platform_buttons.values()),
          "a manual tick clears the active platform pill")

    # Borderless tonal styling, focus kept, dark/light platform contrast.
    check("border: none" in cd3._row_style(True) and cd3._row_style(True) != cd3._row_style(False),
          "rows are borderless with tonal selected feedback")
    check(":focus" in cd3._make_row_checkbox().styleSheet(), "row checkboxes keep a focus indicator")
    for _bg in ("#111318", "#f3f4f8"):
        cd3.background_color = _bg
        cd3._cs_apply_theme()
        cd3._refresh_view()
        app.processEvents()
        _t = cd3._cs_theme_tokens
        _sheet = cd3._shell.styleSheet()
        check("QPushButton#csPlatform:checked" in _sheet
              and f"background: {_t['accent']}" in _sheet
              and "QPushButton#csPlatform:focus" in _sheet,
              f"platform buttons are separate rounded buttons with active/focus feedback ({_bg})")
        check(get_contrast_ratio(_t["on_accent"], _t["accent"]) >= 4.5,
              f"active platform button contrasts on {_bg} ({_t['on_accent']} on {_t['accent']})")
    cd3.background_color = "#111318"
    cd3._cs_apply_theme()
    cd3._refresh_view()
    app.processEvents()

    # Hidden macOS/Android depots get no pill at all.
    _ps.setValue("hide_macos_depots", True)
    _ps.setValue("hide_android_depots", True)
    cd4 = ContentDepotSelectionDialog(
        "770000", "Platform Game", _platform_depots(),
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd4.show()
    app.processEvents()
    check(list(cd4._platform_buttons) == ["windows", "linux"],
          f"hidden macOS/Android depots get no pill ({list(cd4._platform_buttons)})")
    _ps.setValue("hide_macos_depots", False)
    _ps.setValue("hide_android_depots", False)
    cd4._refresh_timer.stop()
    cd4.close()

    # --------------------------------- modern view OS filtering + metadata
    print("\n=== modern view hides mac-only depots by default, Advanced shows them ===")
    _ps.setValue("hide_macos_depots", True)
    _ps.setValue("hide_android_depots", True)
    _ps.setValue("show_hidden_depots_in_selector", False)

    def _mac_filter_depots():
        return {
            "900001": {"name": "Win Content", "desc": "[Windows] Win Content",
                       "size": 2_000_000, "oslist": "windows", "osarch": "64",
                       "language": "english", "steamdeck": True,
                       "manifests": {"public": {"size": 2_000_000, "download": 1_000_000}}},
            "900002": {"name": "Mac Content", "desc": "[macOS] Mac Content",
                       "size": 3_000_000, "oslist": "macosx", "osarch": "64",
                       "language": "english",
                       "manifests": {"public": {"size": 3_000_000, "download": 2_000_000}}},
            "900003": {"name": "Shared Content", "desc": "Shared Content",
                       "size": 1_000_000, "oslist": ""},
            "900010": {"name": "Pack Content", "desc": "[Windows] Pack Content",
                       "dlcappid": "900020", "size": 1_000_000, "oslist": "windows",
                       "manifests": {"public": {"size": 1_000_000, "download": 500_000}}},
            "900011": {"name": "Pack Mac Content", "desc": "[macOS] Pack Mac Content",
                       "dlcappid": "900020", "size": 1_000_000, "oslist": "macosx"},
        }

    cd_mac = ContentDepotSelectionDialog(
        "900000", "Mac Filter Game", _mac_filter_depots(),
        dlc_catalog={"900020": "Mac Pack"},
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd_mac.show()
    app.processEvents()
    cd_mac._refresh_view()
    app.processEvents()

    _mtable = cd_mac.table_widget
    _mac_kind = next(
        str(_mtable.item(i, 0).data(Qt.ItemDataRole.UserRole + 2))
        for i in range(_mtable.rowCount())
        if str(_mtable.item(i, 0).data(Qt.ItemDataRole.UserRole)) == "900002"
    )
    check(_mac_kind == "hidden_depot",
          "the classic table carries the mac depot as a hidden row for the modern view")
    check(("depot", "900002") not in cd_mac._row_checkboxes
          and ("depot", "900001") in cd_mac._row_checkboxes
          and ("depot", "900003") in cd_mac._row_checkboxes
          and ("group", "900020") in cd_mac._row_checkboxes,
          "content page omits the mac-only base/DLC depots, keeps Windows+shared")
    _content_labels = [w.text() for w in cd_mac._group_list.findChildren(QLabel)]
    check("macOS" not in _content_labels and "Other OS" not in _content_labels
          and "Shared" in _content_labels,
          "content rows badge Shared/Windows specifically, no macOS or other-OS pills")
    check(any(t == "Depot 900001 · x64 · EN · Steam Deck" for t in _content_labels),
          "base row shows depot id with arch/language/Deck metadata under its name")
    check("Windows" in cd_mac._summary_platform.text()
          and "macOS" not in cd_mac._summary_platform.text(),
          f"summary names the selected platform ({cd_mac._summary_platform.text()!r})")
    check("Download est.: unknown" in cd_mac._summary_sizes.text()
          and "Additional disk:" in cd_mac._summary_sizes.text()
          and not cd_mac._summary_sizes.text().split("Additional disk:")[-1].startswith(" unknown"),
          f"summary marks the unknown download estimate, keeps known disk ({cd_mac._summary_sizes.text()!r})")
    check(cd_mac._cs_size_estimates(["900001"]) == (1_000_000, 2_000_000),
          "recorded manifest download/disk sizes are summed exactly")
    check(cd_mac._cs_size_estimates(["900003"])[0] is None,
          "a depot with no recorded download size stays unknown, never invented")

    cd_mac._advanced_btn.setChecked(True)
    app.processEvents()
    _adv_ids = [str(cd_mac._depot_table.item(r, 0).text()) for r in range(cd_mac._depot_table.rowCount())]
    check("900002" in _adv_ids and "900011" in _adv_ids,
          "Advanced lists the mac-only depots the content page filtered out")
    _mac_adv_row = _adv_ids.index("900002")
    _mac_holder = cd_mac._depot_table.cellWidget(_mac_adv_row, 1)
    _mac_pills = [w.text() for w in _mac_holder.findChildren(QLabel)] if _mac_holder else []
    _mac_tip = cd_mac._depot_table.item(_mac_adv_row, 1).toolTip()
    check("macOS" in _mac_pills and "Other OS" not in _mac_pills,
          f"Advanced mac row carries a specific macOS badge ({_mac_pills})")
    check("Depot 900002" in _mac_tip and "Status:" in _mac_tip and "Hidden depot" in _mac_tip
          and "Platform: macOS" in _mac_tip,
          "Advanced tooltip carries id, status and platform metadata")
    cd_mac._advanced_btn.setChecked(False)
    app.processEvents()

    # Operation wording comes from the caller, AT0-M keeps its own label.
    cd_mac._operation_label = "Install"
    cd_mac._update_table_headers()
    check(cd_mac.download_btn.text().startswith("Install"),
          f"the CTA uses the caller's operation label ({cd_mac.download_btn.text()!r})")
    cd_mac._update_summary()
    check(cd_mac._summary_heading.text() == "Your install",
          f"summary heading follows the operation ({cd_mac._summary_heading.text()!r})")
    cd_mac._is_atom_mode = True
    cd_mac._update_table_headers()
    check(cd_mac.download_btn.text().startswith("Register to AT0-M"),
          "AT0-M registration keeps its label over the operation label")
    cd_mac._is_atom_mode = False
    cd_mac._operation_label = "Verify & Repair"
    cd_mac._update_table_headers()
    check(cd_mac.download_btn.text().startswith("Verify && Repair"),
          f"CTA escapes '&' for display ({cd_mac.download_btn.text()!r})")
    cd_mac._update_summary()
    check(cd_mac._summary_heading.text() == "Your verify & Repair",
          f"summary heading keeps single '&' ({cd_mac._summary_heading.text()!r})")
    cd_mac._refresh_timer.stop()
    cd_mac.close()

    # A preselected hidden mac depot is not silently lost by filtering.
    cd_mac2 = ContentDepotSelectionDialog(
        "900000", "Mac Filter Game", _mac_filter_depots(),
        dlc_catalog={"900020": "Mac Pack"},
        selected_depots=["900002"],
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd_mac2.show()
    app.processEvents()
    cd_mac2._refresh_view()
    app.processEvents()
    check("900002" in {str(x) for x in cd_mac2.get_selected_depots()},
          "a preselected mac depot keeps its tick while filtered from the content page")
    check("hidden" in cd_mac2._summary_sub.text()
          and "macOS" in cd_mac2._summary_platform.text(),
          f"summary flags the hidden selection instead of hiding it ({cd_mac2._summary_sub.text()!r})")
    check("macos" not in cd_mac2._platform_buttons and "windows" in cd_mac2._platform_buttons,
          "hidden macOS gets no platform pill by default")
    cd_mac2._platform_buttons["windows"].click()
    cd_mac2._refresh_view()
    app.processEvents()
    check("900002" in {str(x) for x in cd_mac2.get_selected_depots()},
          "a platform preset never silently unticks the filtered hidden depot")
    _ps.setValue("hide_macos_depots", False)
    _ps.setValue("hide_android_depots", False)
    _ps.setValue("show_hidden_depots_in_selector", False)
    cd_mac2._refresh_timer.stop()
    cd_mac2.close()

    # Locked storage stays a non-interactive display in the modern view.
    cd_locked = ContentDepotSelectionDialog(
        "770000", "Platform Game", _platform_depots(),
        show_storage=True, is_single_depot=False, lock_storage=True,
        library_path=str(Path(_TMP) / "SteamLibrary"),
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd_locked.show()
    app.processEvents()
    check(getattr(cd_locked, "_locked_storage_btn", None) is not None
          and not cd_locked._locked_storage_btn.isEnabled(),
          "locked storage stays non-interactive in the modern view")
    check(not hasattr(cd_locked, "_drive_combo"), "locked storage offers no drive picker")
    check(list(cd_locked._platform_buttons) == ["windows", "linux", "macos", "android"],
          "platform presets stay available when storage is locked")
    cd_locked._refresh_timer.stop()
    cd_locked.close()

    # A custom preselection highlights no pill on open (not a default preset).
    cd6 = ContentDepotSelectionDialog(
        "770000", "Platform Game", _platform_depots(),
        selected_depots=["770003"],
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd6.show()
    app.processEvents()
    cd6._refresh_view()
    app.processEvents()
    check(not any(b.isChecked() for b in cd6._platform_buttons.values()),
          "initial highlight reflects a custom preselection, not a preset")
    cd6._refresh_timer.stop()
    cd6.close()
    # --------------------------------------- auto-selection guards
    print("\n=== install auto-selects by default platform; CONFIGURE never does ===")
    from ui.dialogs.depot_selection.operations import DepotOperation

    def _win_linux_depots():
        return {
            "990001": {"name": "Windows Content", "desc": "[Windows] Windows Content",
                       "size": 2_000_000, "oslist": "windows"},
            "990002": {"name": "Linux Content", "desc": "[Linux] Linux Content",
                       "size": 2_000_000, "oslist": "linux"},
            "990003": {"name": "Shared Content", "desc": "Shared Content",
                       "size": 1_000_000, "oslist": ""},
        }

    # selected_depots=None (what an empty saved selection now forwards as)
    # triggers auto-select, resolved through the seeded win-only platforms.
    cd_win = ContentDepotSelectionDialog(
        "990000", "Win Only Game", _win_linux_depots(),
        selected_depots=None,
        supported_platforms=["windows"],
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
        operation=DepotOperation.INSTALL_GAME,
    )
    cd_win.show()
    app.processEvents()
    cd_win._refresh_view()
    app.processEvents()
    check(getattr(cd_win, "_default_platform", "") == "windows",
          f"win-only supported platforms resolve a windows default ({getattr(cd_win, '_default_platform', '')!r})")
    check({str(x) for x in cd_win.get_selected_depots()} == {"990001", "990003"},
          f"install auto-selects windows+shared depots ({sorted(cd_win.get_selected_depots())})")
    check(cd_win._platform_buttons["windows"].isChecked()
          and not cd_win._platform_buttons["linux"].isChecked(),
          "the windows preset pill is highlighted for the windows default")
    cd_win._refresh_timer.stop()
    cd_win.close()

    # CONFIGURE: the saved selection stands even when Steam defaults differ.
    cd_conf = ContentDepotSelectionDialog(
        "990000", "Configure Game", _win_linux_depots(),
        selected_depots=["990002"],
        supported_platforms=["windows"],
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
        operation=DepotOperation.CONFIGURE,
    )
    cd_conf.show()
    app.processEvents()
    cd_conf._refresh_view()
    app.processEvents()
    check({str(x) for x in cd_conf.get_selected_depots()} == {"990002"},
          f"CONFIGURE preserves the saved selection ({sorted(cd_conf.get_selected_depots())})")
    check(not cd_conf._platform_buttons["windows"].isChecked(),
          "CONFIGURE does not highlight the Steam-default preset over a saved selection")
    cd_conf._refresh_timer.stop()
    cd_conf.close()

    # CONFIGURE with no saved selection auto-selects nothing.
    cd_conf_none = ContentDepotSelectionDialog(
        "990000", "Configure Game", _win_linux_depots(),
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
        operation=DepotOperation.CONFIGURE,
    )
    cd_conf_none.show()
    app.processEvents()
    check(cd_conf_none.get_selected_depots() == [],
          f"CONFIGURE without a saved selection auto-selects nothing ({cd_conf_none.get_selected_depots()})")
    cd_conf_none._refresh_timer.stop()
    cd_conf_none.close()

    cd3._refresh_timer.stop()
    cd3.close()

    # --------------------------------- collapsing cover hero (both pages)
    print("\n=== content view collapsing cover hero follows the active page scroll ===")
    import time as _time

    def _cover_pump_until(cond, timeout=3.0):
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            app.processEvents()
            if cond():
                return True
            _time.sleep(0.01)
        app.processEvents()
        return bool(cond())

    def _cover_pump_for(seconds):
        deadline = _time.monotonic() + seconds
        while _time.monotonic() < deadline:
            app.processEvents()
            _time.sleep(0.01)
        app.processEvents()

    cd_cover = ContentDepotSelectionDialog(
        "2185060", "Scroll Cover Game", make_depots(30),
        header_url="",
        show_storage=True, is_single_depot=False,
        branch="public", branches={"public": {}}, require_proxy=True,
    )
    cd_cover.show()
    cd_cover.resize(800, 560)
    app.processEvents()
    cd_cover._refresh_view()
    app.processEvents()
    _group_bar = cd_cover._group_list.verticalScrollBar()
    _group_bar.setValue(0)
    _cover_pump_until(lambda: cd_cover.header_label.height() >= cd_cover.HERO_H)
    _size_cover0 = (cd_cover.width(), cd_cover.height())
    check(cd_cover._cover_scroll_bar is _group_bar and _group_bar.maximum() > 0
          and cd_cover.header_label.height() == 132,
          f"cover starts at the 132px banner, bound to the group list "
          f"(hero={cd_cover.header_label.height()}, max={_group_bar.maximum()})")

    _group_bar.setValue(_group_bar.maximum())
    _collapsed_ok = _cover_pump_until(lambda: cd_cover.header_label.height() <= 44)
    _cover_pump_for(0.3)
    check(_collapsed_ok and cd_cover.header_label.height() <= 44,
          f"scrolling the group list down collapses the hero toward 40px "
          f"(hero={cd_cover.header_label.height()})")
    check((cd_cover.width(), cd_cover.height()) == _size_cover0,
          "dialog size unchanged while the hero collapses on the group page")

    if _group_bar.value() == 0:
        # Range clamped to 0 at full collapse: setValue(0) cannot emit, so a
        # wheel-up tick on the viewport is the restore path (see cover mixin).
        from PyQt6.QtCore import QPointF
        from PyQt6.QtGui import QWheelEvent

        _vp = cd_cover._group_list.viewport()
        _vg = _vp.mapToGlobal(QPoint(100, 100))
        app.sendEvent(_vp, QWheelEvent(
            QPointF(100, 100), QPointF(_vg.x(), _vg.y()),
            QPoint(0, 0), QPoint(0, 120), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
    else:
        _group_bar.setValue(0)
    _restored_ok = _cover_pump_until(
        lambda: cd_cover.header_label.height() >= cd_cover.HERO_H)
    _cover_pump_for(0.2)
    check(_restored_ok and cd_cover.header_label.height() == 132,
          f"scrolling back to the top restores the 132px hero "
          f"(hero={cd_cover.header_label.height()})")

    cd_cover._advanced_btn.setChecked(True)
    _cover_pump_for(0.3)
    _raw_bar = cd_cover._depot_table.verticalScrollBar()
    _size_raw0 = (cd_cover.width(), cd_cover.height())
    check(cd_cover._content_stack.currentIndex() == 1
          and cd_cover._cover_scroll_bar is _raw_bar and _raw_bar.maximum() > 0
          and cd_cover.header_label.height() == 132,
          f"raw page rebinds the cover to the depot table, hero full at its top "
          f"(hero={cd_cover.header_label.height()}, max={_raw_bar.maximum()})")
    _raw_bar.setValue(_raw_bar.maximum())
    _raw_collapsed_ok = _cover_pump_until(lambda: cd_cover.header_label.height() <= 44)
    _cover_pump_for(0.3)
    check(_raw_collapsed_ok and cd_cover.header_label.height() <= 44
          and (cd_cover.width(), cd_cover.height()) == _size_raw0,
          f"scrolling the raw depot list collapses the hero too, size unchanged "
          f"(hero={cd_cover.header_label.height()})")

    _hero_at_close = cd_cover.header_label.height()
    cd_cover._refresh_timer.stop()
    cd_cover.close()
    _cover_pump_for(0.2)
    check(getattr(cd_cover, "_cover_scroll_bar", None) is None
          and getattr(cd_cover, "_cover_viewport", None) is None
          and getattr(cd_cover, "_cover_anim", None) is None,
          "close unbinds the cover scrollbar and viewport filter")
    _group_bar.setValue(0)
    _raw_bar.setValue(0)
    _cover_pump_for(0.2)
    check(cd_cover.header_label.height() == _hero_at_close,
          "scrolling after close is inert (no bound cover handler left)")

    cd2._refresh_timer.stop()
    cd2.close()
    cd._refresh_timer.stop()
    cd.close()
    app.processEvents()

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL DEPOT DIALOG BUILD TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
