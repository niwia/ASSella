#!/usr/bin/env python3
"""Test which tab a DLC-only install lands on.

DLC-only mode downloads a game's DLC depots while the game itself stays on
Steam.  That makes it a Steam-tab game: it must never be counted or listed as
an ACCELA install, and the AT0-M correlation must not pull it over either.

    python3 scripts/test_library_tabs.py
"""
import sys
from pathlib import Path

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
    from ui.dialogs.library.filter_sort import game_is_dlc_only

    print("=== the record's own flag decides ===")
    check(game_is_dlc_only({"appid": "262060", "is_dlc_only": True}) is True,
          "a marked record is DLC-only")
    check(game_is_dlc_only({"appid": "262060", "is_dlc_only": False}) is False,
          "an explicitly unmarked record is a normal install")

    print("=== records from before the field existed fall back to the setting ===")
    check(game_is_dlc_only({"appid": ""}) is False, "no app id is never DLC-only")
    check(game_is_dlc_only({"appid": "N/A"}) is False, "a placeholder id is never DLC-only")
    check(game_is_dlc_only({"appid": "not-a-number"}) is False,
          "a non-numeric id is never DLC-only")
    # A real id with no field asks the persisted setting; the answer is a bool
    # either way, and this suite must not depend on what is set on this machine.
    answered = game_is_dlc_only({"appid": "228980"})
    check(isinstance(answered, bool), "a real id answers yes or no, never None")

    print("=== normal open is ASSella-only; other sources load on explicit switch ===")
    gl_source = (SRC_DIR / "ui" / "dialogs" / "gamelibrary.py").read_text()
    tab_source = (SRC_DIR / "ui" / "dialogs" / "library" / "tab_bar.py").read_text()
    init_seg = gl_source.split("self._steam_tab_games = load_steam_cache()", 1)[1].split(
        "self._setup_window()", 1)[0]
    check("_trigger_steam_scan" not in init_seg,
          "opening the dialog starts no Steam scan")
    check("start background scan immediately" not in gl_source,
          "an empty Steam cache no longer triggers a scan on open")
    check("self._active_tab = TAB_ACCELA" in gl_source,
          "the dialog defaults to the ASSella tab")
    check("self._current_tab = TAB_ACCELA" in tab_source,
          "the tab bar defaults to ASSella")
    tab_seg = gl_source.split("def _on_tab_changed", 1)[1].split(
        "def _trigger_steam_scan", 1)[0]
    check("tab == TAB_STEAM" in tab_seg and "_trigger_steam_scan()" in tab_seg,
          "switching to the Steam tab explicitly triggers the Steam scan")

    source = (SRC_DIR / "ui" / "dialogs" / "library" / "filter_sort.py").read_text()
    refresh_seg = source.split("def _refresh_game_list", 1)[1].split(
        "def _compute_deferred_enrichment", 1)[0]
    gate = refresh_seg.find("if active_tab == TAB_STEAM")
    check(gate != -1, "the Steam source is gated on the Steam tab")
    check(gate < refresh_seg.find("get_owned_steam_appids()"),
          "owned Steam appids are read only behind the Steam-tab gate")
    check('"active_tab": active_tab' in refresh_seg,
          "the deferred snapshot carries the active source")
    check("_steam_tab_count" in refresh_seg,
          "non-Steam opens keep the last known Steam tab count")

    compute_seg = source.split("def _compute_deferred_enrichment", 1)[1].split(
        "def _run_deferred_enrichment", 1)[0]
    check('snapshot.get("active_tab")' in compute_seg,
          "deferred enrichment is told which source is active")
    check("TAB_ATOM" in compute_seg and "TAB_ACCELA" in compute_seg,
          "pending scans run only for the active source")

    from ui.dialogs.library.filter_sort import LibraryFilterSortMixin
    steam_enrichment = LibraryFilterSortMixin._compute_deferred_enrichment({
        "active_tab": "steam", "installed_aids": [], "plugin_lib": {},
        "cfg_path": None, "dlc_only_cache": {}, "manifests_dir": None,
    })
    check(steam_enrichment == {
        "ws_keys": None, "manifest_mtimes": {},
        "pending_atom": [], "pending_assella": [],
    }, "a Steam-tab refresh computes no ASSella/AT0-M pending work")

    print("=== inline toolbar replaces the floating options button ===")
    check("SelectionFab" not in gl_source
          and 'QPushButton("options", self)' not in gl_source,
          "no floating options button is created")
    check("self.selection_fab = None" in gl_source,
          "the old FAB attribute is inert for legacy probes")
    check("self.overflow_button = QPushButton" in gl_source,
          "the toolbar has an overflow button")
    check("self.selection_bar.setVisible(False)" in gl_source,
          "the bulk-actions bar starts hidden")
    check("self.btn_move_atom.clicked.connect(self._on_move_to_atom_action_clicked)" in gl_source,
          "Move to AT0-M is a direct bulk-bar action")
    check("self.btn_update.clicked.connect(self._on_update_action_clicked)" in gl_source,
          "Update Selected is a direct bulk-bar action")
    check("self.btn_uninstall.clicked.connect(self._on_uninstall_action_clicked)" in gl_source,
          "Uninstall Selected is a direct bulk-bar action")
    check("self.search_input.setMinimumWidth(90)" in gl_source,
          "search shrinks at narrow widths instead of forcing 320px")
    check("self.sort_button.clicked.connect(self._show_sort_menu)" in gl_source,
          "sort stays reachable from the inline toolbar")

    actions_source = (SRC_DIR / "ui" / "dialogs" / "library" / "actions.py").read_text()
    check("selection_bar.setVisible(self._select_mode and count > 0)" in actions_source,
          "bulk actions appear only on selection")
    options_seg = actions_source.split("def _show_options_menu", 1)[1].split(
        "def _toggle_select_mode", 1)[0]
    check('"Scan for LUA"' in options_seg and '"Scan Steam Libraries"' in options_seg
          and '"Select All"' in options_seg,
          "the overflow menu keeps the scan and select-all features reachable")
    check("_exec_toolbar_menu(menu)" in options_seg,
          "the overflow menu drops from the toolbar")

    print("=== floating-inset search row above the source filters ===")
    check('setObjectName("LibrarySearchIsland")' in gl_source,
          "search lives in its own floating-inset island row")
    check(gl_source.find("self.search_island") < gl_source.find("self.tab_bar = LibraryTabBar"),
          "the search island is created above the source filter row")
    check("setClearButtonEnabled(True)" in gl_source,
          "clearing the query is one click")
    check("source_filter_changed" in tab_source and "def set_search_mode" in tab_source,
          "source buttons double as search filters while searching")
    check("_pre_search_tab" in source and "_build_all_sources_dataset" in source,
          "search builds every source once and restores the prior tab on clear")
    check("_maybe_trigger_steam_scan_for_search" in source,
          "the first query may kick the lazy Steam scan once")
    check('"search_all": _searching' in source,
          "deferred pending scans know a search spans every source")

    print("=== both tabs skip DLC-only records ===")
    check(source.count("and not game_is_dlc_only(g)") >= 1,
          "the managed set leaves DLC-only games out")
    check("if game_is_dlc_only(g):" in source,
          "the ACCELA tab list filters DLC-only games")
    check("if g.get(\"is_accela_install\") and not (" not in source,
          "no ACCELA tab branch is left without the DLC-only filter")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL LIBRARY TAB TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
