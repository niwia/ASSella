#!/usr/bin/env python3
"""Hermetic tests for the main-window game search.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_top_bar_search.py
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

_TOPBAR_ROOT = tempfile.mkdtemp(prefix="top-bar-search-env-")
atexit.register(lambda: shutil.rmtree(_TOPBAR_ROOT, ignore_errors=True))
_TOPBAR_HOME = Path(_TOPBAR_ROOT) / "home"
(_TOPBAR_HOME / ".local" / "share").mkdir(parents=True, exist_ok=True)
(_TOPBAR_HOME / ".config").mkdir(parents=True, exist_ok=True)
(_TOPBAR_HOME / ".cache").mkdir(parents=True, exist_ok=True)
os.environ["HOME"] = str(_TOPBAR_HOME)
os.environ["XDG_DATA_HOME"] = str(_TOPBAR_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_TOPBAR_HOME / ".config")
os.environ["XDG_CACHE_HOME"] = str(_TOPBAR_HOME / ".cache")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QMainWindow

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core import morrenus_api
from ui.bottom_titlebar import BottomTitleBar

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)


def main():
    app = QApplication.instance() or QApplication([])
    window = QMainWindow()
    window.resize(900, 600)
    window.game_manager = SimpleNamespace(
        games={"10": {"appid": "10", "game_name": "Local Game"}},
        get_game=lambda app_id: {"appid": app_id} if app_id == "10" else None,
    )
    window.fetch_requests = []
    window.open_fetch_dialog = lambda initial_query="": window.fetch_requests.append(initial_query)
    titlebar = BottomTitleBar(window)
    titlebar.setGeometry(0, 0, 900, 42)
    search = titlebar.search_controller

    print("=== search field and dropdown belong to the main window ===")
    check(search.input.parentWidget() is titlebar, "search field is embedded in the actual title bar")
    check(search.panel.parentWidget() is window, "results panel is a main-window child")
    search._position_panel()
    check(search.panel.x() >= 0 and search.panel.y() > 0, "results panel positions below its field")
    check(search.panel.width() == search.input.width(), "results panel width strictly matches the search bar width")

    print("=== results panel stays inside a bottom-docked title bar ===")
    titlebar.setGeometry(0, window.height() - 42, window.width(), 42)
    app.processEvents()
    field_top = search.input.mapTo(window, search.input.rect().topLeft()).y()
    search._position_panel()
    check(
        search.panel.y() + search.panel.height() <= window.height(),
        "results panel is not clipped when the title bar sits at the bottom (the default)",
    )
    check(
        search.panel.y() + search.panel.height() <= field_top,
        "results panel opens upwards above the field when there is no room below",
    )
    titlebar.setGeometry(0, 0, 900, 42)
    app.processEvents()

    print("=== API and local library entries share the existing ranking policy ===")
    old_search = morrenus_api.search_games
    morrenus_api.search_games = lambda query: {
        "results": [
            {"appid": "20", "name": "Local Game Deluxe"},
            {"appid": "30", "name": "Other Game"},
        ],
        "raw_total": 2,
    }
    try:
        result = search._search_games(
            "Local Game", [{"appid": "10", "game_name": "Local Game"}]
        )
    finally:
        morrenus_api.search_games = old_search
    ids = [game.get("appid") for game in result["results"]]
    check("10" in ids, "local game data comes from game_manager.games snapshot")
    check("20" in ids, "API suggestions are included")
    check("raw_total" in result, "ranking returns the established search result shape")

    print("=== selecting a result hands off to the existing fetch workflow ===")
    from PyQt6.QtWidgets import QListWidgetItem
    item = QListWidgetItem("Local Game")
    item.setData(Qt.ItemDataRole.UserRole, ("10", "Local Game"))
    search._on_item_clicked(item)
    check(window.fetch_requests == ["10"], "selected AppID starts the existing fetch path")

    print("=== search widgets show type pill / OS logos only from meta ===")
    from ui.widgets.search_item_widget import SearchItemWidget, SearchTileWidget, SearchCompactWidget

    base_game = SearchItemWidget(
        "Cool Game", "10", False,
        meta={"type": "game", "app_type": "game", "is_dlc": False, "is_demo": False},
        parent=window,
    )
    check(base_game.type_lbl.text() == "" and base_game.type_lbl.isHidden(), "base game has no content-type pill")
    check(not base_game.platform_chips, "platforms absent -> no OS logos guessed")
    check(base_game.controller_lbl is None, "no controller chip without controller_support")

    dlc_game = SearchItemWidget(
        "Cool Game DLC Pack", "20", False,
        meta={
            "type": "dlc", "platforms": {"windows": True, "linux": True, "mac": False},
            "controller_support": "full", "header_image": "h.jpg", "is_dlc": True,
        },
        parent=window,
    )
    check(dlc_game.type_lbl.text() == "DLC" and not dlc_game.type_lbl.isHidden(), "dlc meta shows the DLC pill")
    check(set(dlc_game.platform_chips) == {"Linux", "Windows"}, "OS logos shown only for supported platforms")
    check(dlc_game.platform_chips["Linux"].toolTip() == "Linux"
          and dlc_game.platform_chips["Linux"].accessibleName() == "Linux", "Linux logo tooltip/accessible name")
    check(dlc_game.platform_chips["Windows"].toolTip() == "Windows"
          and dlc_game.platform_chips["Windows"].accessibleName() == "Windows", "Windows logo tooltip/accessible name")
    check(all(not w.text() and w.pixmap() is not None and not w.pixmap().isNull()
              for w in dlc_game.platform_chips.values()),
          "platform logos are icons, not text chips")
    check("76,175,80" in dlc_game.platform_chips["Linux"].parentWidget().styleSheet(),
          "Linux logo sits on the green highlight pill")
    check(dlc_game.controller_lbl is None and not hasattr(dlc_game, "controller_chip"),
          "no Controller chip even with full controller_support")

    soundtrack = SearchItemWidget("Cool Game Soundtrack", "30", False, parent=window)
    check(soundtrack.type_lbl.text() == "Soundtrack", "title marker shows the Soundtrack pill without meta")

    tile = SearchTileWidget(
        "Cool Game Demo", "40", False,
        meta={"type": "demo", "platforms": ["linux"], "is_demo": True},
        parent=window,
    )
    check(tile.type_lbl.text() == "Demo", "tile shows the Demo pill from meta type")
    check(set(tile.platform_chips) == {"Linux"}, "tile shows the Linux logo from meta platforms")
    check(tile.platform_chips["Linux"].toolTip() == "Linux"
          and not tile.platform_chips["Linux"].text(), "tile Linux logo is an icon with a tooltip")

    compact_row = SearchCompactWidget(
        "Cool Game Demo", "50", False,
        meta={"type": "demo", "platforms": {"linux": True}, "controller_support": "full"},
        parent=window,
    )
    check(compact_row.type_lbl.text() == "Demo" and not compact_row.type_lbl.isHidden(),
          "compact widget shows a tiny type tag")
    check(set(compact_row.platform_chips) == {"Linux"}
          and compact_row.platform_chips["Linux"].toolTip() == "Linux"
          and not compact_row.platform_chips["Linux"].text(),
          "compact widget shows the tiny Linux logo (no text chip)")
    check(compact_row.controller_lbl is None, "compact widget shows no controller chip")
    plain_row = SearchCompactWidget("Cool Game", "10", False, parent=window)
    check(plain_row.type_lbl.text() == "" and plain_row.type_lbl.isHidden(), "compact base game has no type tag")
    check(not plain_row.platform_chips, "compact widget without platforms shows no OS logo")

    print("=== top-bar results forward meta to the widget ===")
    fetched = []
    original_fetch = search._fetch_image
    search._fetch_image = lambda widget, app_id, generation: fetched.append((widget, app_id))
    try:
        search._add_result(
            {
                "game_id": "60", "game_name": "Cool Game DLC Pack", "type": "dlc",
                "platforms": {"linux": True}, "header_image": "https://example.test/h.jpg",
            },
            search.generation, 0,
        )
    finally:
        search._fetch_image = original_fetch
    top_widget = search.results.itemWidget(search.results.item(search.results.count() - 1))
    check(top_widget is not None and top_widget.meta.get("header_image") == "https://example.test/h.jpg",
          "top-bar widget receives the result header_image in meta")
    check(top_widget is not None and top_widget.meta.get("type") == "dlc" and top_widget.type_lbl.text() == "DLC",
          "top-bar widget receives type meta and shows the pill")
    check(top_widget is not None and set(top_widget.platform_chips) == {"Linux"}
          and top_widget.platform_chips["Linux"].toolTip() == "Linux",
          "top-bar widget receives platform meta and shows the tiny Linux logo")
    for w in (base_game, dlc_game, soundtrack, tile, compact_row, plain_row):
        w.deleteLater()

    from utils.settings import get_settings
    settings = get_settings()

    print("=== title bar search optional toggle test ===")
    window.show()
    # 1. When toggle is disabled (default): title label and classic search button visible, widget hidden
    settings.remove("title_bar_search_enabled")
    titlebar.refresh_search_mode()
    check(titlebar.search_controller.input.isHidden(), "search input is hidden when the setting is unset (the default)")
    check(not titlebar.title_label.isHidden(), "ASSella title label is visible by default")
    check(not titlebar.search_button.isHidden(), "Search button is visible by default")

    # 2. When toggle is disabled: title label and classic search button visible, widget hidden
    settings.setValue("title_bar_search_enabled", False)
    titlebar.refresh_search_mode()
    check(titlebar.search_controller.input.isHidden(), "search input is hidden when title_bar_search_enabled is False")
    check(not titlebar.title_label.isHidden(), "ASSella title label is visible when title_bar_search_enabled is False")
    check(not titlebar.search_button.isHidden(), "Search button is visible when title_bar_search_enabled is False")

    # 3. When toggle is enabled: search widget visible, title label and search button hidden
    settings.setValue("title_bar_search_enabled", True)
    titlebar.refresh_search_mode()
    check(not titlebar.search_controller.input.isHidden(), "search input is visible when title_bar_search_enabled is True")
    check(titlebar.title_label.isHidden(), "ASSella title label is hidden when title_bar_search_enabled is True")
    check(titlebar.search_button.isHidden(), "Search button is hidden when title_bar_search_enabled is True")

    # Leave the developer's setting unset so the next run starts from the default.
    settings.remove("title_bar_search_enabled")
    titlebar.refresh_search_mode()

    main_source = (SRC_DIR / "ui" / "main_window.py").read_text()
    check("def open_fetch_dialog(self, initial_query: str = \"\")" in main_source,
          "fetch workflow accepts a selected AppID")

    generation = search.generation
    search.close()
    check(search.generation == generation + 1, "closing invalidates any outstanding search response")
    window.close()
    del app
    if _failures:
        print(f"FAILED: {len(_failures)} check(s): {', '.join(_failures)}")
        return 1
    print(f"ALL TOP BAR SEARCH TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
