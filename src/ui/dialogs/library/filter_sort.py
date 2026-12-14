import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtWidgets import QListWidgetItem

from ui.dialogs.library.widgets import (
    CARD_GAP,
    CARD_HEIGHT,
    CARD_MIN_WIDTH,
    GameItemWidget,
    GameTileWidget,
    GameCompactWidget,
    format_size,
    game_is_steam_row,
)
from ui.dialogs.library.tab_bar import TAB_ACCELA, TAB_ATOM, TAB_STEAM

try:
    from managers.db_manager import DatabaseManager
except ImportError:
    DatabaseManager = None

logger = logging.getLogger(__name__)

INITIAL_CHUNK_SIZE = 8
SUBSEQUENT_CHUNK_SIZE = 16


def game_is_dlc_only(game: dict) -> bool:
    """Whether a library record is a DLC-only install.

    DLC-only mode downloads just a game's DLC depots; the game itself is still
    played from Steam, so the record belongs on the Steam tab.  The scan records
    the mode on each game record, with the persisted setting as a fallback for
    records built before that field existed.
    """
    flag = game.get("is_dlc_only")
    if flag is not None:
        return bool(flag)
    aid = str(game.get("appid", "")).strip()
    if not aid or aid in ("0", "N/A", "unknown"):
        return False
    from utils.dlc_helpers import is_dlc_only_mode
    return bool(is_dlc_only_mode(aid))



class LibraryFilterSortMixin:
    """Mixin for game list sorting, searching, populating, and badge caching."""

    _current_pinned_cache = None

    @classmethod
    def _get_sort_key(cls, game: dict, sort_option: str):
        """Helper for sorting keys."""
        if sort_option in ("name_asc", "name_desc"):
            return str(game.get("game_name", "")).lower()
        if sort_option in ("size_asc", "size_desc"):
            try:
                return int(game.get("size_on_disk") or 0)
            except (ValueError, TypeError):
                return 0
        if sort_option == "appid":
            try:
                return int(game.get("appid", 0))
            except (ValueError, TypeError):
                return 0
        if sort_option == "recently_installed":
            lu = game.get("last_updated")
            if lu:
                try:
                    val = float(lu)
                    if val > 0:
                        return val
                except (ValueError, TypeError):
                    pass
            path = (
                game.get("accela_marker_path")
                or game.get("depot_downloader_path")
                or game.get("appmanifest_path")
                or game.get("install_path", "")
            )
            if path and os.path.exists(path):
                try:
                    return float(os.path.getmtime(path))
                except (OSError, TypeError):
                    pass
            return 0.0
        if sort_option == "pinned_first":
            appid = str(game.get("appid", "0"))
            pinned_cache = getattr(cls, "_current_pinned_cache", None)
            if pinned_cache is not None:
                is_pinned = appid in pinned_cache
            else:
                from utils.settings import get_settings
                is_pinned = get_settings().value(f"pin_build/{appid}", False, type=bool)
            return (0 if is_pinned else 1, str(game.get("game_name", "")).lower())
        if sort_option == "update_first":
            # Games with an update available sort first (0), then everything else (1)
            has_update = game.get("update_status") == "update_available"
            return (0 if has_update else 1, str(game.get("game_name", "")).lower())
        if sort_option == "dlc_only_first":
            # Same predicate the badge uses: the record flag first, the setting
            # only as a fallback, so sorting can never disagree with the row.
            is_dlc = game_is_dlc_only(game)
            return (0 if is_dlc else 1, str(game.get("game_name", "")).lower())
        return str(game.get("game_name", "")).lower()

    def _sort_games(self, games: list) -> list:
        sort_option = self.sort_combo.currentData()
        reverse = sort_option in ("name_desc", "size_desc", "recently_installed")
        LibraryFilterSortMixin._current_pinned_cache = getattr(self, "_pinned_cache", {})
        try:
            return sorted(
                games,
                key=lambda g: self._get_sort_key(g, sort_option),
                reverse=reverse,
            )
        finally:
            LibraryFilterSortMixin._current_pinned_cache = None

    def _on_sort_changed(self) -> None:
        if hasattr(self, "sort_button") and hasattr(self, "sort_combo"):
            self.sort_button.setText(f"{self.sort_combo.currentText()} ▾")
            self.sort_button.setToolTip(f"Sort by: {self.sort_combo.currentText()}")
        if self.settings:
            sort_option = self.sort_combo.currentData()
            self.settings.setValue("library_sort_option", sort_option)
        self._refresh_game_list()

    # -- search lifecycle -----------------------------------------------------
    # Idle: the list holds exactly the normal tab source. The first
    # non-empty query switches the dataset to every source (built once in
    # _refresh_game_list, tagged per game); further keystrokes and source
    # filter toggles only re-filter in place. Clearing the query rebuilds
    # the normal source the search started from.

    def _current_search_query(self) -> str:
        if hasattr(self, "search_input"):
            return self.search_input.text().strip().lower()
        return str(getattr(self, "_search_query", "") or "").strip().lower()

    @staticmethod
    def _library_source_for(game: dict) -> str:
        """Source tag for a game record (falls back to its classification)."""
        src = game.get("_library_source")
        if src in (TAB_ACCELA, TAB_ATOM, TAB_STEAM):
            return src
        if game.get("is_steam_tab"):
            return TAB_STEAM
        if (
            game.get("atom_pending")
            or game.get("is_atom")
            or game.get("is_vapor")
            or game.get("is_plugin_game")
        ):
            return TAB_ATOM
        return TAB_ACCELA

    def _game_matches_search(self, game: dict, query: str, searching: bool) -> bool:
        if not isinstance(game, dict):
            return False
        if query:
            name = str(game.get("game_name", "")).lower()
            appid = str(game.get("appid", "")).lower()
            if query not in name and query not in appid:
                return False
        if searching:
            source_filter = getattr(self, "_search_source_filter", None)
            if source_filter and self._library_source_for(game) != source_filter:
                return False
        return True

    def _search_tab_label(self, searching: bool) -> str:
        if searching:
            source_filter = getattr(self, "_search_source_filter", None)
            if source_filter == TAB_STEAM:
                return "Steam (Beta)"
            if source_filter == TAB_ATOM:
                return "AT0-M"
            if source_filter == TAB_ACCELA:
                return "ASSella"
            return "all sources"
        active_tab = getattr(self, "_active_tab", "")
        if active_tab == TAB_STEAM:
            return "Steam (Beta)"
        if active_tab == TAB_ATOM:
            return "AT0-M"
        return "ASSella"

    def _maybe_trigger_steam_scan_for_search(self) -> None:
        """Kick the lazy Steam scan at most once per search session.

        Cached Steam games are searched as-is; the ACF scan runs only when
        nothing is cached and it has not run this session, and never again
        for later keystrokes in the same search (the request flag is reset
        when the query is cleared). The scan itself stays on the executor.
        """
        if (
            getattr(self, "_closing", False)
            or getattr(self, "_steam_scan_in_progress", False)
            or getattr(self, "_steam_scanned_this_session", False)
            or getattr(self, "_search_steam_scan_requested", False)
            or getattr(self, "_steam_tab_games", [])
        ):
            return
        trigger = getattr(self, "_trigger_steam_scan", None)
        if trigger is None:
            return
        self._search_steam_scan_requested = True
        trigger()

    def _on_search_source_filter_changed(self, source) -> None:
        """Narrow/unfilter the live search to one source (or all sources)."""
        if not getattr(self, "_is_searching", False) and not self._current_search_query():
            return
        self._search_source_filter = source if source in (TAB_ACCELA, TAB_ATOM, TAB_STEAM) else None
        tab_bar = getattr(self, "tab_bar", None)
        if tab_bar is not None:
            tab_bar.set_source_filter(self._search_source_filter)
        self._apply_search_filter()

    def _prune_selection_to_visible(self) -> None:
        """Drop selected appids that are hidden, Steam-catalogue or pending.

        Bulk actions must never reach a row the current search/filter made
        invisible, so selection is intersected with the actionable visible
        rows whenever the search filter re-applies.
        """
        selected = getattr(self, "_selected_appids", None)
        games_list = getattr(self, "games_list", None)
        if not selected or games_list is None:
            return
        visible = set()
        for i in range(games_list.count()):
            item = games_list.item(i)
            if not item or item.isHidden():
                continue
            data = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(data, dict):
                continue
            if (
                game_is_steam_row(data, getattr(self, "_active_tab", ""))
                or data.get("atom_pending")
                or data.get("assella_pending")
            ):
                continue
            aid = str(data.get("appid", "")).strip()
            if aid and aid not in ("0", "N/A", "unknown"):
                visible.add(aid)
        keep = selected & visible
        if keep == selected:
            return
        selected.intersection_update(keep)
        for i in range(games_list.count()):
            item = games_list.item(i)
            if not item:
                continue
            widget = games_list.itemWidget(item)
            if isinstance(widget, GameItemWidget):
                appid = str((getattr(widget, "game_data", None) or {}).get("appid", "")).strip()
                widget.set_selected(appid in selected)
        footer = getattr(self, "_update_selection_footer", None)
        if callable(footer):
            footer()

    def _build_all_sources_dataset(self, manager_games: list, steam_unmanaged: list) -> list:
        """Union of every source for search, deduped by AppID.

        Copies are tagged with ``_library_source`` (and ``is_steam_tab`` for
        Steam rows) so filtering and source-safe actions work in search
        mode, where ``_active_tab`` still names the pre-search source.
        Managed classification wins over the Steam catalogue for the same
        AppID; ASSella DLC-only games reach the Steam side through
        ``steam_unmanaged`` exactly as on the Steam tab.
        """
        out: list = []
        seen: set = set()

        def _add(raw: dict, source: str, is_steam: bool = False) -> None:
            game = dict(raw)
            aid = str(game.get("appid", "")).strip()
            if aid and aid not in ("0", "N/A", "unknown"):
                if aid in seen:
                    return
                seen.add(aid)
            game["_library_source"] = source
            game["is_steam_tab"] = bool(is_steam)
            out.append(game)

        for g in manager_games:
            if g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game"):
                _add(g, TAB_ATOM)
            elif (
                g.get("is_accela_install")
                and not game_is_dlc_only(g)
                and not (g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game"))
            ):
                _add(g, TAB_ACCELA)
        for g in steam_unmanaged:
            _add(g, TAB_STEAM, is_steam=True)
        return out

    def _on_search_changed(self) -> None:
        query = self.search_input.text().strip().lower()
        if query in ("wwssafafba", "wwssadadba"):
            from utils.settings import get_settings
            s = self.settings or get_settings()
            if not s.value("konami_settings_unlocked", False, type=bool):
                s.setValue("konami_settings_unlocked", True)
                s.sync()
                logger.info("[GameLibrary] Keyboard cheat code unlocked Settings tab.")
        self._search_query = query
        was_searching = bool(getattr(self, "_is_searching", False))
        if query and not was_searching:
            # First non-empty query: remember the normal source, search all.
            self._pre_search_tab = getattr(self, "_active_tab", TAB_ACCELA)
            self._is_searching = True
            self._search_source_filter = None
            tab_bar = getattr(self, "tab_bar", None)
            if tab_bar is not None:
                tab_bar.set_search_mode(True)
                tab_bar.set_source_filter(None)
        elif not query and was_searching:
            # Cleared: restore the prior normal source, drop any narrowing.
            self._is_searching = False
            self._search_source_filter = None
            self._search_steam_scan_requested = False
            restored = getattr(self, "_pre_search_tab", TAB_ACCELA)
            self._active_tab = restored
            tab_bar = getattr(self, "tab_bar", None)
            if tab_bar is not None:
                if tab_bar.current_tab() != restored:
                    tab_bar.set_current_tab(restored)
                tab_bar.set_search_mode(False)
        self.search_timer.start(50)

    def _apply_search_filter(self) -> None:
        """Fast in-place item filtering by toggling visibility without rebuilding widgets.

        Entering or leaving search changes the dataset shape, so that one
        transition rebuilds via _refresh_game_list; every keystroke and
        source-filter toggle within a shape is handled in place here.
        """
        if self._closing or not hasattr(self, "games_list"):
            return

        query = self._current_search_query()
        searching = bool(query)
        if searching != bool(getattr(self, "_applied_search_active", False)):
            if not getattr(self, "_refreshing", False):
                self._refresh_game_list()
            return

        # If list is not populated yet or currently refreshing, run full refresh instead
        if getattr(self, "_refreshing", False) or (self.games_list.count() == 0 and not getattr(self, "_initial_refresh_done", False) and not getattr(self, "_is_chunking", False)):
            if not getattr(self, "_refreshing", False):
                self._refresh_game_list()
            return

        tab_label = self._search_tab_label(searching)

        loaded_count = self.games_list.count()
        total_count = getattr(self, "_tab_total_games_count", loaded_count)
        if total_count == 0:
            if hasattr(self, "info_label") and self.info_label:
                if (
                    (getattr(self, "_active_tab", "") == TAB_STEAM and not searching)
                    or (searching and getattr(self, "_steam_scan_in_progress", False))
                ) and getattr(self, "_steam_scan_in_progress", False):
                    self.info_label.setText("Scanning Steam libraries for installed games... Please wait.")
                elif searching:
                    self.info_label.setText(f"Found 0 matching game(s) in {tab_label} - Total Size: 0 B")
                else:
                    self.info_label.setText(f"Found 0 {tab_label} game(s) - Total Size: 0 B")
            return

        filtered_total = total_count
        if searching and getattr(self, "_search_source_filter", None):
            dataset = getattr(self, "_sorted_dataset", None) or []
            if dataset:
                filtered_total = sum(
                    1 for g in dataset
                    if self._library_source_for(g) == self._search_source_filter
                )

        self.games_list.setUpdatesEnabled(False)
        visible_count = 0
        visible_size = 0
        try:
            for i in range(loaded_count):
                item = self.games_list.item(i)
                if not item:
                    continue
                data = item.data(Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict):
                    continue

                matches = self._game_matches_search(data, query, searching)
                item.setHidden(not matches)
                if matches:
                    visible_count += 1
                    visible_size += int(data.get("size_on_disk") or 0)
        finally:
            self.games_list.setUpdatesEnabled(True)
            # Icon-grid cells reflow around hidden cards.
            self.games_list.scheduleDelayedItemsLayout()

        if searching:
            self._prune_selection_to_visible()

        if hasattr(self, "info_label") and self.info_label:
            if query:
                self.info_label.setText(
                    f"Showing {visible_count} of {filtered_total} {tab_label} game(s) - "
                    f"Total Size: {format_size(visible_size)}"
                )
            else:
                display_size = getattr(self, "_tab_total_games_size", visible_size)
                self.info_label.setText(
                    f"Found {total_count} {tab_label} game(s) - "
                    f"Total Size: {format_size(display_size)}"
                )

    def _refresh_game_list(self) -> None:
        if self._closing:
            return

        self._refreshing = True

        # Cancel any active image fetches and clear the queue
        for fetcher in list(self._active_fetchers.values()):
            try:
                fetcher.stop()
            except Exception:
                pass
        self._active_fetchers.clear()
        self._image_fetch_queue.clear()
        self._pending_image_fetches.clear()
        self._current_fetches = 0

        self.games_list.clear()
        self._items_by_appid.clear()
        self._manifest_mtimes.clear()
        self._pinned_cache = {}
        self._branch_cache = {}
        self._dlc_only_cache = {}

        # Pre-warm settings in one single allKeys pass to avoid thousands of per-card queries
        if self.settings:
            try:
                from utils.build_identity import read_installed_build

                for k in self.settings.allKeys():
                    if k.startswith("pin_build/"):
                        if self.settings.value(k, False, type=bool):
                            appid = k[len("pin_build/"):]
                            bid = read_installed_build(appid, settings=self.settings)
                            self._pinned_cache[appid] = bid
                    elif k.startswith("installed_branch/"):
                        appid = k[len("installed_branch/"):]
                        val = self.settings.value(k, "public", type=str)
                        if val and val != "public":
                            self._branch_cache[appid] = val
                    elif k.startswith("dlc_only_mode/"):
                        appid = k[len("dlc_only_mode/"):]
                        if self.settings.value(k, False, type=bool):
                            self._dlc_only_cache[appid] = True
            except Exception as e:
                logger.warning(f"Failed to populate settings caches: {e}")

        # Deferred enrichment (workshop-key prewarm + hubcap manifest scan):
        # both walk DBs/files/config before a single row paints, but neither
        # changes which installed games belong on the tab. They run on the
        # dialog's managed executor after the initial chunk (see
        # _submit_deferred_enrichment) and are applied in place, guarded by
        # the load generation. Until then rows use the widget-level
        # fallbacks, exactly as a cache miss did before.
        self._prewarmed_ws_keys = None
        manifests_dir = None
        try:
            from utils.helpers import get_base_path
            manifests_dir = get_base_path() / "hubcap_manifests"
        except Exception as e:
            logger.debug(f"Failed to locate hubcap_manifests: {e}")

        active_tab = getattr(self, "_active_tab", TAB_ACCELA)
        _searching = bool(self._current_search_query())
        if _searching:
            self._maybe_trigger_steam_scan_for_search()
        all_manager_games = self.game_manager.get_all_games() if self.game_manager else []
        steam_games = getattr(self, "_steam_tab_games", [])
        mgr_by_appid = {
            str(g.get("appid", "")).strip(): g
            for g in all_manager_games
            if g.get("appid") not in (None, "", "0", "N/A", "unknown")
        }

        # Steam source loads only on an explicit Steam-tab switch or an
        # all-source search: owned appids, AdditionalApps and the
        # managed/DLC classification below are not read on a normal
        # ASSella (or AT0-M) open. cfg_path and
        # plugin_lib are still snapshotted for the deferred pending scan
        # of the active source (plain file reads, no Steam library scan).
        cfg_path = None
        try:
            from utils.yaml_config_manager import get_user_config_path

            cfg_path = get_user_config_path()
        except Exception as _silent_err:
            logger.debug("[Library] Could not locate SLSsteam config in filter_sort: %s", _silent_err)

        plugin_lib = {}
        try:
            from utils.plugin_games import get_all_plugin_games

            plugin_lib = get_all_plugin_games(active_only=True) or {}
        except Exception as _silent_err:
            logger.debug("[Library] Could not read plugin_library in filter_sort: %s", _silent_err)

        steam_unmanaged = []
        if active_tab == TAB_STEAM or _searching:
            additional_apps = set()
            cfg_path = None
            try:
                from utils.yaml_config_manager import get_user_config_path
                from utils.yaml.apps import get_additional_apps

                cfg_path = get_user_config_path()
                if cfg_path and cfg_path.exists():
                    additional_apps = {
                        str(a).strip() for a in (get_additional_apps(cfg_path) or []) if str(a).strip()
                    }
            except Exception as _silent_err:
                logger.debug("[Library] Could not read AdditionalApps in filter_sort: %s", _silent_err)

            owned_appids = set()
            try:
                from core.steam_helpers import get_owned_steam_appids

                owned_appids = {str(a).strip() for a in (get_owned_steam_appids() or ()) if str(a).strip()}
            except Exception as _silent_err:
                logger.debug("[Library] Could not read owned Steam appids in filter_sort: %s", _silent_err)

            ignore_demos = False
            try:
                from utils.settings import get_settings

                ignore_demos = bool(get_settings().value("ignore_steam_demos", False, type=bool))
            except Exception as _silent_err:
                logger.debug("[Library] Could not read ignore_steam_demos setting: %s", _silent_err)

            from utils.library_rules import (
                is_demo_game_name,
                is_placeholder_game_name,
                resolve_best_game_name,
            )

            # Collect all AppIDs managed exclusively by ACCELA or AT0-M so they don't appear in Steam tab
            managed_appids = set()
            for g in all_manager_games:
                aid = str(g.get("appid", "")).strip()
                if aid and aid not in ("0", "N/A", "unknown"):
                    if game_is_dlc_only(g):
                        # Only ASSella DLC-only games bypass managed_appids to appear on the Steam tab.
                        # AT0-M DLC-only games remain managed and stay on the AT0-M tab.
                        if not (g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game")):
                            continue
                    if g.get("is_accela_install") or g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game"):
                        managed_appids.add(aid)
            managed_appids.update(additional_apps)
            for p_aid in plugin_lib.keys():
                managed_appids.add(str(p_aid).strip())

            # Steam tab games: owned Steam games not in AdditionalApps, plus owned ASSella DLC-only games
            seen_steam_aids = set()
            steam_unmanaged = []

            def _prepare_steam_entry(raw_g: Dict[str, Any], aid: str) -> Optional[Dict[str, Any]]:
                if not aid or aid in seen_steam_aids:
                    return None
                if aid in additional_apps or aid not in owned_appids:
                    return None
                entry = dict(raw_g)
                mgr = mgr_by_appid.get(aid)
                if int(entry.get("size_on_disk") or 0) <= 0 and mgr and int(mgr.get("size_on_disk") or 0) > 0:
                    entry["size_on_disk"] = mgr["size_on_disk"]
                if is_placeholder_game_name(entry.get("game_name"), aid):
                    entry["game_name"] = resolve_best_game_name(
                        aid,
                        (mgr.get("game_name") if mgr else None, entry.get("game_name")),
                        fallback_installdir=str(entry.get("install_dir") or ""),
                    )
                if ignore_demos and is_demo_game_name(entry.get("game_name")):
                    return None
                return entry

            for g in steam_games:
                aid = str(g.get("appid", "")).strip()
                is_atom_game = bool(g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game") or aid in managed_appids)
                is_assella_dlc_only = game_is_dlc_only(g) and not is_atom_game
                if is_assella_dlc_only:
                    prepared = _prepare_steam_entry(g, aid)
                    if prepared is not None:
                        steam_unmanaged.append(prepared)
                        seen_steam_aids.add(aid)
                elif (
                    aid not in managed_appids
                    and not g.get("is_accela_install")
                    and not g.get("is_atom")
                ):
                    prepared = _prepare_steam_entry(g, aid)
                    if prepared is not None:
                        steam_unmanaged.append(prepared)
                        seen_steam_aids.add(aid)

            # Include any owned ASSella DLC-only games from manager that might not have been in steam_games
            for g in all_manager_games:
                aid = str(g.get("appid", "")).strip()
                is_atom_game = bool(g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game") or aid in managed_appids)
                if aid and game_is_dlc_only(g) and not is_atom_game and aid not in seen_steam_aids:
                    prepared = _prepare_steam_entry(g, aid)
                    if prepared is not None:
                        steam_unmanaged.append(prepared)
                        seen_steam_aids.add(aid)

        # Pending (registered-but-not-downloaded) games are computed with the
        # deferred enrichment below: their scans (Steam libraries, appmanifest
        # reads, config.yaml, name lookups) must not block the first paint.
        # Installed-game counts are exact already; the tab totals are topped
        # up with the pending counts when the enrichment lands.
        self._pending_atom_games = []
        self._pending_assella_games = []

        accela_total = sum(
            1
            for g in all_manager_games
            if g.get("is_accela_install")
            and not game_is_dlc_only(g)
            and not (g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game"))
        )
        atom_total = sum(
            1
            for g in all_manager_games
            if g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game")
        )
        if active_tab == TAB_STEAM or _searching:
            steam_total = len(steam_unmanaged)
            self._steam_tab_count = steam_total
        else:
            # Steam source not loaded on this open: keep the last known
            # Steam count (raw cache size until the tab is first visited).
            steam_total = getattr(self, "_steam_tab_count", len(steam_games))
        self._base_tab_counts = {
            "accela": accela_total,
            "atom": atom_total,
            "steam": steam_total,
        }

        if hasattr(self, "tab_bar"):
            self.tab_bar.update_counts(accela=accela_total, atom=atom_total, steam=steam_total)

        # Select game dataset based on active tab (or every source when searching)
        if _searching:
            games = self._build_all_sources_dataset(all_manager_games, steam_unmanaged)
        elif active_tab == TAB_STEAM:
            for g in steam_unmanaged:
                g["is_steam_tab"] = True
            games = list(steam_unmanaged)
        elif active_tab == TAB_ATOM:
            games = [
                g
                for g in all_manager_games
                if g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game")
            ]
        else:
            games = [
                g
                for g in all_manager_games
                if g.get("is_accela_install")
                and not game_is_dlc_only(g)
                and not (g.get("is_atom") or g.get("is_vapor") or g.get("is_plugin_game"))
            ]
        # Pending games for this tab are merged into `games` (in sort order)
        # by _apply_deferred_enrichment when the background scan lands.
        
        games = self._sort_games(games)

        # Store tab totals for instantaneous info_label display
        self._tab_total_games_count = len(games)
        self._tab_total_games_size = sum(int(g.get("size_on_disk") or 0) for g in games)
        # The list now holds this dataset shape; _apply_search_filter uses
        # these flags to keep later keystrokes in-place instead of rebuilding.
        self._applied_search_active = _searching
        self._applied_source_filter = (
            getattr(self, "_search_source_filter", None) if _searching else None
        )

        # Increment generation counter to discard obsolete chunking timers from earlier refreshes
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        current_gen = self._load_generation

        initial_chunk = games[:INITIAL_CHUNK_SIZE]
        remaining_games = games[INITIAL_CHUNK_SIZE:]
        self._is_chunking = bool(remaining_games)
        # Authoritative dataset/tail for this generation. The deferred
        # enrichment merges pending games into these (see
        # _apply_deferred_enrichment) instead of rebuilding the list, and
        # _process_next_game_chunk always re-reads _chunk_remaining so a
        # merge that lands mid-stream is picked up by the next chunk tick.
        self._sorted_dataset = list(games)
        self._chunk_remaining = list(remaining_games)
        self._deferred_enrichment_gen = None

        # Optimize: freeze widget repaints during batch insertion of initial viewport slice
        self.games_list.setUpdatesEnabled(False)
        try:
            for game in initial_chunk:
                self._add_game_to_list(game)
        finally:
            self.games_list.setUpdatesEnabled(True)

        _schedule_grid = getattr(self, "_schedule_grid_update", None)
        if callable(_schedule_grid):
            _schedule_grid()

        self._initial_refresh_done = True
        self._refreshing = False

        if active_tab == TAB_STEAM and getattr(self, "_steam_scan_in_progress", False) and len(games) == 0:
            if hasattr(self, "info_label") and self.info_label:
                self.info_label.setText("Scanning Steam libraries for installed games... Please wait.")
        else:
            self._apply_search_filter()

        # Start loading images for visible items immediately
        QTimer.singleShot(40, self._start_pending_image_fetches)

        if remaining_games:
            QTimer.singleShot(
                5,
                lambda: self._process_next_game_chunk(remaining_games, current_gen, active_tab),
            )
        else:
            if active_tab != TAB_STEAM:
                QTimer.singleShot(250, self._populate_ratings_badges)

        # First paint is on screen (initial chunk above); now hand the slow
        # pre-scans to the managed worker. The snapshot is plain data copied
        # on this thread — the worker never touches Qt widgets or QSettings.
        self._submit_deferred_enrichment(
            current_gen,
            {
                "active_tab": active_tab,
                "search_all": _searching,
                "installed_aids": [
                    str(g.get("appid", "")).strip() for g in all_manager_games
                ],
                "plugin_lib": plugin_lib,
                "cfg_path": cfg_path,
                "dlc_only_cache": dict(self._dlc_only_cache),
                "manifests_dir": str(manifests_dir) if manifests_dir is not None else None,
            },
        )

    # ------------------------------------------------------------------
    # Deferred enrichment: workshop keys, manifest mtimes and pending-game
    # scans. Computed off the GUI thread from a plain-data snapshot, then
    # applied on the GUI thread under the load-generation guard so a stale
    # result (tab/sort/search refresh or close in between) is discarded.
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_deferred_enrichment(snapshot: dict) -> dict:
        """The slow pre-scans, as a pure function of `snapshot`.

        Runs on the dialog's managed executor: filesystem, SQLite and
        config.yaml work only — no Qt widgets, no QSettings object (every
        input the scans need was copied into the snapshot on the GUI
        thread), so there is nothing thread-unsafe to touch.

        Only the active source's work runs: ASSella opens compute the
        ASSella pending scan, AT0-M opens the AT0-M pending scan, and the
        Steam tab (which shows neither pending list nor badges) computes
        none of it. A search snapshot ("search_all") computes both pending
        scans because its dataset spans every source. Snapshots without
        "active_tab" keep the legacy compute-everything behaviour.
        """
        active_tab = snapshot.get("active_tab")
        search_all = bool(snapshot.get("search_all"))
        ws_keys = None
        if active_tab != TAB_STEAM or search_all:
            try:
                from utils.workshop_helpers import build_prewarmed_workshop_keys
                ws_keys = build_prewarmed_workshop_keys()
            except Exception as e:
                logger.debug(f"Failed to prewarm workshop keys: {e}")

        manifest_mtimes: dict = {}
        if active_tab != TAB_STEAM or search_all:
            try:
                manifests_dir = snapshot.get("manifests_dir")
                if manifests_dir and Path(manifests_dir).exists():
                    with os.scandir(manifests_dir) as entries:
                        for entry in entries:
                            if entry.is_file() and entry.name.startswith("accela_fetch_") and entry.name.endswith(".zip"):
                                parts = entry.name.split("_")
                                if len(parts) >= 3:
                                    appid_part = parts[2].split(".")[0]
                                    try:
                                        manifest_mtimes[appid_part] = entry.stat().st_mtime
                                    except Exception:
                                        pass
            except Exception as e:
                logger.warning(f"Failed to pre-scan hubcap_manifests: {e}")

        installed_aids = snapshot.get("installed_aids") or []

        pending_atom: list = []
        if search_all or active_tab in (None, TAB_ATOM):
            try:
                from utils.atom_pending import get_pending_atom_games
                pending_atom = get_pending_atom_games(
                    installed_aids, plugin_lib=snapshot.get("plugin_lib")
                ) or []
            except Exception as e:
                logger.debug(f"[Library] Pending AT0-M games unavailable: {e}")

        pending_assella: list = []
        if search_all or active_tab in (None, TAB_ACCELA):
            try:
                from utils.assella_pending import get_pending_assella_games
                pending_assella = get_pending_assella_games(
                    installed_aids,
                    cfg_path=snapshot.get("cfg_path"),
                    plugin_lib=snapshot.get("plugin_lib"),
                    dlc_only_cache=snapshot.get("dlc_only_cache"),
                ) or []
            except Exception as e:
                logger.debug(f"[Library] Pending ASSella games unavailable: {e}")

        return {
            "ws_keys": ws_keys,
            "manifest_mtimes": manifest_mtimes,
            "pending_atom": pending_atom,
            "pending_assella": pending_assella,
        }

    def _run_deferred_enrichment(self, gen: int, snapshot: dict) -> None:
        """Executor entry point: compute off-thread, deliver on the GUI thread."""
        try:
            result = self._compute_deferred_enrichment(snapshot)
        except Exception:
            logger.exception("[Library] Deferred enrichment failed")
            result = {
                "ws_keys": None,
                "manifest_mtimes": {},
                "pending_atom": [],
                "pending_assella": [],
            }
        from utils.main_thread import post_to_main_thread
        post_to_main_thread(self._apply_deferred_enrichment, gen, result)

    def _submit_deferred_enrichment(self, gen: int, snapshot: dict) -> None:
        executor = getattr(self, "executor", None)
        if executor is not None:
            try:
                executor.submit(self._run_deferred_enrichment, gen, snapshot)
                return
            except RuntimeError:
                # Executor already shut down (dialog closing): the
                # generation/closing guard would discard the result anyway.
                logger.debug("[Library] Deferred enrichment executor unavailable")
                return
        # Hosts without a managed worker (headless tests): still defer past
        # the first paint and still generation-check the apply.
        QTimer.singleShot(
            0,
            lambda gen=gen, snapshot=snapshot: self._apply_deferred_enrichment(
                gen, self._compute_deferred_enrichment(snapshot)
            ),
        )

    def _apply_deferred_enrichment(self, gen: int, result: dict) -> None:
        """Apply one generation's enrichment to the already-painted rows."""
        if getattr(self, "_closing", False):
            return
        if gen != getattr(self, "_load_generation", 0):
            return  # Stale: a newer refresh (or close) superseded this scan.
        if getattr(self, "_deferred_enrichment_gen", None) == gen:
            return  # Idempotent: never merge the same scan twice.
        self._deferred_enrichment_gen = gen

        result = result or {}
        if result.get("ws_keys") is not None:
            self._prewarmed_ws_keys = result["ws_keys"]
        if result.get("manifest_mtimes") is not None:
            self._manifest_mtimes = dict(result["manifest_mtimes"])

        pending_atom = list(result.get("pending_atom") or [])
        pending_assella = list(result.get("pending_assella") or [])
        self._pending_atom_games = pending_atom
        self._pending_assella_games = pending_assella

        active_tab = getattr(self, "_active_tab", TAB_ACCELA)
        games_list = getattr(self, "games_list", None)

        # Refresh badges/manifest labels in place on rows that painted
        # before the caches landed. Widget identity (and therefore image,
        # selection and scroll state) is preserved; the Steam tab shows
        # neither, mirroring _populate_ratings_badges.
        if games_list is not None and (
            active_tab != TAB_STEAM or getattr(self, "_applied_search_active", False)
        ):
            for i in range(games_list.count()):
                item = games_list.item(i)
                if not item:
                    continue
                widget = games_list.itemWidget(item)
                if not isinstance(widget, GameItemWidget):
                    continue
                if game_is_steam_row(
                    getattr(widget, "game_data", None), getattr(self, "_active_tab", "")
                ):
                    continue
                try:
                    widget.update_status(
                        widget.game_data.get("update_status", "cannot_determine")
                    )
                except Exception as e:
                    logger.debug(f"[Library] Deferred badge refresh failed: {e}")

        # Tab counts were published without pending games; top them up now
        # that the scans have landed (both tabs, whichever is showing).
        base_counts = getattr(self, "_base_tab_counts", None)
        if base_counts and hasattr(self, "tab_bar"):
            try:
                self.tab_bar.update_counts(
                    accela=base_counts.get("accela", 0) + len(pending_assella),
                    atom=base_counts.get("atom", 0) + len(pending_atom),
                    steam=base_counts.get("steam"),
                )
            except Exception as e:
                logger.debug(f"[Library] Deferred count update failed: {e}")

        if getattr(self, "_applied_search_active", False):
            # Search dataset spans every source: merge both pending lists,
            # tagged so source filtering and selection pruning see them.
            pending_for_tab = []
            for _pending, _source in (
                (pending_assella, TAB_ACCELA),
                (pending_atom, TAB_ATOM),
            ):
                for _game in _pending:
                    _tagged = dict(_game)
                    _tagged["_library_source"] = _source
                    _tagged["is_steam_tab"] = False
                    pending_for_tab.append(_tagged)
        elif active_tab == TAB_ATOM:
            pending_for_tab = pending_atom
        elif active_tab == TAB_STEAM:
            pending_for_tab = []
        else:
            pending_for_tab = pending_assella
        if not pending_for_tab:
            return

        dataset = list(getattr(self, "_sorted_dataset", []) or [])
        present_appids = {str(g.get("appid", "")).strip() for g in dataset}
        new_pending = [
            g for g in pending_for_tab
            if str(g.get("appid", "")).strip() not in present_appids
        ]
        if not new_pending:
            return

        combined = self._sort_games(dataset + new_pending)
        self._sorted_dataset = combined
        self._tab_total_games_count = len(combined)
        self._tab_total_games_size = sum(
            int(g.get("size_on_disk") or 0) for g in combined
        )

        if getattr(self, "_is_chunking", False):
            # Rows are still streaming in. The boundary is the combined-order
            # index of the *last already-loaded row*: pending games sorted
            # before it are inserted there now (insertItem shifts the loaded
            # rows down; their widgets are untouched), and everything after
            # it — pending games included — is the true remaining suffix the
            # chunk processor streams next. Comparing against the loaded
            # *count* instead would misplace a pending game that sorts after
            # the count-th loaded row but before the last loaded row (its
            # combined index is inflated by earlier pending inserts).
            # NOTE: item.data() hands back a *copy* of the game dict (QVariant
            # round-trip), so identity matching against `combined` can never
            # work. Match the on-screen AppIDs onto `combined` as a
            # subsequence in screen order instead: occurrence order handles
            # duplicate AppIDs, and pending AppIDs never collide with dataset
            # AppIDs (filtered above), so the match is unambiguous.
            loaded_appids: list = []
            if games_list is not None:
                for i in range(games_list.count()):
                    item = games_list.item(i)
                    if not item:
                        continue
                    data = item.data(Qt.ItemDataRole.UserRole)
                    if isinstance(data, dict):
                        loaded_appids.append(str(data.get("appid", "")).strip())

            boundary = -1
            matched = 0
            for idx, game in enumerate(combined):
                if matched >= len(loaded_appids):
                    break
                if str(game.get("appid", "")).strip() == loaded_appids[matched]:
                    boundary = idx
                    matched += 1

            new_ids = {id(g) for g in new_pending}
            insert_now = [
                (idx, g) for idx, g in enumerate(combined)
                if id(g) in new_ids and idx < boundary
            ]
            if games_list is not None and insert_now:
                games_list.setUpdatesEnabled(False)
                try:
                    for idx, game in insert_now:
                        self._add_game_to_list(game, row=idx)
                finally:
                    games_list.setUpdatesEnabled(True)
                starter = getattr(self, "_start_pending_image_fetches", None)
                if starter is not None:
                    QTimer.singleShot(40, starter)

            self._chunk_remaining = list(combined[boundary + 1:])
            if insert_now:
                self._apply_search_filter()
            return

        if games_list is None:
            return

        # All rows are on screen: insert the pending rows at their sorted
        # positions (ascending, so earlier inserts don't shift later ones).
        new_ids = {id(g) for g in new_pending}
        games_list.setUpdatesEnabled(False)
        try:
            for row, game in enumerate(combined):
                if id(game) in new_ids:
                    self._add_game_to_list(game, row=row)
        finally:
            games_list.setUpdatesEnabled(True)

        starter = getattr(self, "_start_pending_image_fetches", None)
        if starter is not None:
            QTimer.singleShot(40, starter)
        # Re-apply the live search filter so pending rows honour (and are
        # counted by) whatever query is currently in the box.
        self._apply_search_filter()

    def _process_next_game_chunk(
        self,
        remaining_games: list,
        gen: int,
        active_tab: str,
    ) -> None:
        """Cooperatively stream subsequent game cards into the list via the Qt event loop."""
        if getattr(self, "_closing", False) or getattr(self, "_load_generation", 0) != gen:
            return

        # The tracked tail is authoritative: deferred enrichment may have
        # merged pending games into it since this tick was scheduled.
        tracked = getattr(self, "_chunk_remaining", None)
        if tracked is not None:
            remaining_games = tracked

        chunk = remaining_games[:SUBSEQUENT_CHUNK_SIZE]
        rest = remaining_games[SUBSEQUENT_CHUNK_SIZE:]
        self._chunk_remaining = rest

        query = self.search_input.text().strip().lower() if hasattr(self, "search_input") else ""
        searching = bool(query)

        self.games_list.setUpdatesEnabled(False)
        try:
            for game in chunk:
                self._add_game_to_list(game)
                if query:
                    matches = self._game_matches_search(game, query, searching)
                    appid = str(game.get("appid", "0"))
                    item = self._items_by_appid.get(appid)
                    if item:
                        item.setHidden(not matches)
        finally:
            self.games_list.setUpdatesEnabled(True)
            self.games_list.scheduleDelayedItemsLayout()

        # Trigger batch image loader for newly added items
        if getattr(self, "_pending_image_fetches", None):
            QTimer.singleShot(40, self._start_pending_image_fetches)

        if rest:
            if query:
                self._apply_search_filter()
            QTimer.singleShot(
                5,
                lambda: self._process_next_game_chunk(rest, gen, active_tab),
            )
        else:
            self._is_chunking = False
            self._apply_search_filter()
            if active_tab != TAB_STEAM:
                QTimer.singleShot(150, self._populate_ratings_badges)

    def _add_game_to_list(self, game: dict, row=None) -> int:
        """Creates and adds a single game widget to the list. Returns size.

        `row` inserts at that index instead of appending (used to slot
        deferred pending games into their sorted position); the default
        appends, preserving the streaming-chunk behaviour.
        """
        size = game.get("size_on_disk", 0)
        appid = str(game.get("appid", "0"))
        is_selected = appid in self._selected_appids

        widget = GameItemWidget(
            game,
            "—" if game.get("atom_pending") else format_size(size),
            self.accent_color,
            self.background_color,
            select_mode=self._select_mode,
            is_selected=is_selected,
            applist_2_0_enabled=self.applist_2_0_enabled,
            parent_dialog=self,
        )

        item = QListWidgetItem()
        item.setData(Qt.ItemDataRole.UserRole, game)
        _grid = self.games_list.gridSize()
        if _grid.isValid() and _grid.width() > CARD_MIN_WIDTH:
            item.setSizeHint(QSize(max(CARD_MIN_WIDTH, _grid.width() - CARD_GAP), CARD_HEIGHT))
        else:
            item.setSizeHint(widget.sizeHint())
        if row is None or row >= self.games_list.count():
            self.games_list.addItem(item)
        else:
            self.games_list.insertItem(row, item)
        self.games_list.setItemWidget(item, widget)

        # Save to lookup index
        if appid not in ("0", "N/A", "unknown"):
            self._items_by_appid[appid] = item

        app_id = str(game.get("appid", "0"))
        if app_id in ("0", "N/A", "unknown"):
            self.executor.submit(self._resolve_and_update_item, item, game)
        else:
            self._pending_image_fetches.append((item, app_id))

        return size

    def _resolve_and_update_item(self, item: QListWidgetItem, game_data: dict) -> None:
        """Resolve AppID in a background thread and update the item."""
        name = game_data.get("game_name")
        resolved_appid = self._resolve_appid_by_name(name)
        if resolved_appid:
            game_data["appid"] = resolved_appid
            QTimer.singleShot(
                0, lambda: self._update_item_with_resolved_id(item, game_data)
            )

    def _populate_ratings_badges(self) -> None:
        if self._closing:
            return
        if getattr(self, "_active_tab", "") == "steam" and not getattr(
            self, "_applied_search_active", False
        ):
            return

        from core.ratings import prefetch_protondb_for_appids

        appids_to_prefetch = []
        count = self.games_list.count()
        for i in range(count):
            item = self.games_list.item(i)
            if not item:
                continue
            widget = self.games_list.itemWidget(item)
            if not isinstance(widget, GameItemWidget):
                continue
            if game_is_steam_row(
                getattr(widget, "game_data", None), getattr(self, "_active_tab", "")
            ):
                continue
            # Paint Denuvo badge immediately (in-memory, instant)
            widget.update_denuvo_badge()
            # Paint ProtonDB badge if already cached (in-memory, instant);
            # if not cached, update_proton_badge() returns after hiding the badge.
            widget.update_proton_badge()
            # Collect appid for background prefetch
            appid = str(widget.game_data.get("appid", "0"))
            if appid and appid not in ("0", "N/A", "unknown"):
                appids_to_prefetch.append(appid)

        # Hand off uncached appids to the background worker queue.
        # The worker will process them sequentially with a 200ms sleep between
        # each request, then fire a debounced UI refresh when done.
        if appids_to_prefetch:
            prefetch_protondb_for_appids(appids_to_prefetch)

    @staticmethod
    def _resolve_appid_by_name(name: str) -> str | None:
        """Search the local database for an AppID by name."""
        if not name or not DatabaseManager:
            return None
        try:
            db = DatabaseManager()
            if not db.conn:
                return None

            cur = db.conn.cursor()
            cur.execute("SELECT appid FROM apps WHERE name = ? COLLATE NOCASE", (name,))
            row = cur.fetchone()
            if row:
                return str(row[0])
        except Exception as e:
            logger.debug(f"DB lookup failed for '{name}': {e}")
        return None

    def _update_item_with_resolved_id(
        self, item: QListWidgetItem, game_data: dict
    ) -> None:
        """Update the item on the main thread with the resolved AppID."""
        if self._closing:
            return
        item.setData(Qt.ItemDataRole.UserRole, game_data)
        appid = game_data.get("appid")
        if appid and appid not in ("0", "N/A", "unknown"):
            self._items_by_appid[appid] = item
        self._fetch_item_image(item, game_data["appid"])
