"""Everything that ticks or unticks rows: cell clicks, select-all, smart
select, the platform and edition presets, DLC-only mode and its
auto-selection rules."""

import logging

from PyQt6.QtCore import Qt, QPoint, QItemSelectionModel, QThread, QTimer, pyqtSignal

from PyQt6.QtWidgets import (
    QApplication,
)

try:
    from ui.dialogs.dlc_warning_dialog import show_dlc_mode_warning
except ImportError:
    show_dlc_mode_warning = None

from ui.dialogs.depot_selection import selection_policy

logger = logging.getLogger(__name__)

# A QThread destroyed while it is still running aborts the process, and the
# dialog can close before the store answers, so finished threads are kept
# referenced here until they end.
_LIVE_EDITION_THREADS: set = set()


class _EditionResolveThread(QThread):
    """Resolve the store's edition tiers without blocking the dialog."""

    resolved = pyqtSignal(object)

    def __init__(self, app_id: str, depots: dict, language: str = "english"):
        super().__init__()
        self._app_id = app_id
        self._depots = depots
        self._language = language

    def run(self) -> None:
        from utils.edition_helpers import resolve_multi_platform_editions

        try:
            editions = resolve_multi_platform_editions(
                self._app_id,
                self._depots,
                language=self._language,
                include_store=True,
                allow_network=True,
            )
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:
            # PICS timeouts are gevent BaseExceptions: emit {} instead of
            # dying here, where the unhandled error would surface on the UI thread.
            logger.debug(f"[DepotSelection] store editions could not be resolved: {exc!r}")
            editions = {}
        self.resolved.emit(editions or {})



class SelectionMixin:
    """Everything that ticks or unticks rows, including the presets and DLC-only mode."""

    def get_selected_depots(self):
        if getattr(self, "_injection_only", False):
            return []
        selected = []
        for i in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(i, 0)
            if id_item is None:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased"):
                continue
            # Exclude depotless DlcData items from download queue
            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))
            if is_depotless:
                continue
            if id_item.checkState() == Qt.CheckState.Checked:
                depot_id = str(id_item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if depot_id and depot_id not in selected:
                    selected.append(depot_id)
        return selected

    def _apply_dlc_auto_selection(self):
        """
        Auto-selects DLC depots when DLC-only mode is active.

        The rules themselves (which depots count as DLC, the Windows/Linux
        conflict, the >= 64 bypass and the 1 KB stub filter) live in
        selection_policy.dlc_auto_selection; this gathers what they need.
        """
        if not getattr(self, "_dlc_only_mode", False):
            return
        if getattr(self, "_has_saved_selection", False) or getattr(self, "_user_interacted", False):
            return

        if hasattr(self, "_multi_platform_editions") and self._multi_platform_editions:
            plat = getattr(self, "_default_platform", "windows")
            eds = self._multi_platform_editions.get(plat) or []
            if not eds:
                eds = next(iter(self._multi_platform_editions.values()), [])
            highest_ed = eds[0] if eds else None
            if highest_ed and highest_ed.get("depot_ids"):
                from utils.dlc_helpers import is_dlc_depot, is_base_game_main_depot
                target_ids = set()
                for did in highest_ed["depot_ids"]:
                    d_data = self.depots.get(did) or self.depots.get(int(did) if did.isdigit() else 0) or {}
                    desc = str(d_data.get("desc") or d_data.get("name") or "")
                    if is_dlc_depot(did, desc=desc, base_appid=str(self.app_id), depot_meta=d_data) and not is_base_game_main_depot(did, desc, str(self.app_id)):
                        target_ids.add(str(did))
                if target_ids:
                    self._apply_depot_checks(target_ids)
                    return

        facts = []
        for i in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(i, 0)
            if not id_item:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased"):
                continue
            depot_id = str(id_item.data(Qt.ItemDataRole.UserRole))
            data = selection_policy.depot_data(self.depots, depot_id)
            desc = str(data.get("desc") or data.get("name") or "")
            cfg_item = self.table_widget.item(i, 1)
            cfg_text = cfg_item.text() if cfg_item else ""
            size = int(data.get("size") or 0)
            if not size:
                sz_col = self.table_widget.columnCount() - 1
                size_item = self.table_widget.item(i, sz_col)
                size = getattr(size_item, "sort_value", 0) or 0
            facts.append(selection_policy.DepotRowFacts(depot_id, desc, cfg_text, size, data))

        selection = selection_policy.dlc_auto_selection(facts, self.app_id)
        self._apply_depot_checks(selection.ids)

    def _apply_depot_checks(self, wanted, *, preserve_hidden_checked: bool = False) -> None:
        """Tick exactly these depot ids, and untick every other selectable row.

        With ``preserve_hidden_checked`` a ticked hidden-depot row keeps its
        tick: the modern view's platform presets use it so an OS-filtered
        depot the user cannot see in the content page is never silently
        unticked by a preset click (it stays visible, ticked, in Advanced).
        """
        wanted = {str(d) for d in wanted}
        self.table_widget.blockSignals(True)
        for i in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(i, 0)
            if id_item is None:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased"):
                continue
            if id_item.data(Qt.ItemDataRole.UserRole + 25):
                # Suspected Steam-owned: untouched by auto-presets; user toggles explicitly
                continue
            if (
                preserve_hidden_checked
                and role == "hidden_depot"
                and id_item.checkState() == Qt.CheckState.Checked
            ):
                continue
            depot_id = str(id_item.data(Qt.ItemDataRole.UserRole))
            is_wanted = (depot_id in wanted)
            if is_wanted:
                if id_item.flags() & Qt.ItemFlag.ItemIsEnabled:
                    id_item.setCheckState(Qt.CheckState.Checked)
            else:
                if id_item.flags() & Qt.ItemFlag.ItemIsEnabled:
                    id_item.setCheckState(Qt.CheckState.Unchecked)
        self.table_widget.blockSignals(False)
        self.anchor_row = -1
        self._update_table_headers()

    def on_depot_cell_clicked(self, row, col):
        id_item = self.table_widget.item(row, 0)
        if id_item is None:
            return

        role = id_item.data(Qt.ItemDataRole.UserRole + 2)
        if role in ("missing", "unreleased"):
            return

        is_owned = bool(id_item.data(Qt.ItemDataRole.UserRole + 25))
        if id_item.flags() == Qt.ItemFlag.NoItemFlags:
            sm = self.table_widget.selectionModel()
            if sm:
                for c in range(self.table_widget.columnCount()):
                    idx = self.table_widget.model().index(row, c)
                    sm.select(idx, QItemSelectionModel.SelectionFlag.Deselect)
            return

        if role == "expander":
            self._hidden_depots_expanded = not getattr(self, "_hidden_depots_expanded", False)
            arrow = "▴" if self._hidden_depots_expanded else "▾"
            action_text = "[Click to collapse]" if self._hidden_depots_expanded else "[Click to expand]"

            id_item.setText(arrow)
            sz_col = self.table_widget.columnCount() - 1
            size_item = self.table_widget.item(row, sz_col)
            if size_item:
                size_item.setText(action_text)

            self.table_widget.blockSignals(True)
            for r in range(self.table_widget.rowCount()):
                it = self.table_widget.item(r, 0)
                if it and it.data(Qt.ItemDataRole.UserRole + 2) == "hidden_depot":
                    self.table_widget.setRowHidden(r, not self._hidden_depots_expanded)
            self.table_widget.blockSignals(False)
            return

        modifiers = QApplication.keyboardModifiers()

        current_state = id_item.checkState()
        new_state = (
            Qt.CheckState.Unchecked
            if current_state == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )

        if new_state == Qt.CheckState.Checked and not self._confirm_dlcdata_unlock(id_item):
            return

        needs_owned_confirm = False
        if not getattr(self, "_suppress_owned_confirm", False):
            if new_state == Qt.CheckState.Checked and is_owned:
                needs_owned_confirm = True
            elif modifiers == Qt.KeyboardModifier.ShiftModifier and self.anchor_row != -1:
                anchor_item = self.table_widget.item(self.anchor_row, 0)
                target_state = anchor_item.checkState() if anchor_item else new_state
                if target_state == Qt.CheckState.Checked:
                    s_row, e_row = min(self.anchor_row, row), max(self.anchor_row, row)
                    for r in range(s_row, e_row + 1):
                        r_item = self.table_widget.item(r, 0)
                        if (
                            r_item is not None
                            and r_item.data(Qt.ItemDataRole.UserRole + 2) in ("normal", "hidden_depot")
                            and (r_item.flags() & Qt.ItemFlag.ItemIsEnabled)
                            and bool(r_item.data(Qt.ItemDataRole.UserRole + 25))
                            and r_item.checkState() != Qt.CheckState.Checked
                        ):
                            needs_owned_confirm = True
                            break
        if needs_owned_confirm:
            from ui.dialogs.themed_message_box import confirm_steam_owned_override
            if not confirm_steam_owned_override(self):
                return

        self._user_interacted = True
        self._has_saved_selection = True
        id_item.setCheckState(new_state)

        if modifiers == Qt.KeyboardModifier.ShiftModifier:
            if self.anchor_row == -1:
                self.anchor_row = row
            else:
                anchor_item = self.table_widget.item(self.anchor_row, 0)
                target_state = anchor_item.checkState() if anchor_item else new_state

                start_row = min(self.anchor_row, row)
                end_row = max(self.anchor_row, row)

                self.table_widget.blockSignals(True)
                for r in range(start_row, end_row + 1):
                    r_item = self.table_widget.item(r, 0)
                    if r_item is not None:
                        r_role = r_item.data(Qt.ItemDataRole.UserRole + 2)
                        if r_role in ("normal", "hidden_depot") and (r_item.flags() & Qt.ItemFlag.ItemIsEnabled):
                            r_item.setCheckState(target_state)
                self.table_widget.blockSignals(False)
        else:
            self.anchor_row = row

        if hasattr(self, "edition_button"):
            self.edition_button.setText("Custom ▾")

        self._update_table_headers()

    def _on_table_selection_changed(self):
        """Immediately deselect any disabled items so no highlight box appears."""
        sm = self.table_widget.selectionModel()
        if not sm:
            return
        to_deselect = []
        for idx in sm.selectedIndexes():
            item = self.table_widget.item(idx.row(), 0)
            if item and item.flags() == Qt.ItemFlag.NoItemFlags:
                to_deselect.append(idx)
        if to_deselect:
            self.table_widget.blockSignals(True)
            for idx in to_deselect:
                sm.select(idx, QItemSelectionModel.SelectionFlag.Deselect)
            self.table_widget.blockSignals(False)

    def _selectable_rows(self):
        """The rows select-all may tick: real, visible depots as (row, item)."""
        for i in range(self.table_widget.rowCount()):
            if self.table_widget.isRowHidden(i):
                continue
            id_item = self.table_widget.item(i, 0)
            if id_item is None:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("missing", "expander", "unreleased"):
                continue
            if not (id_item.flags() & Qt.ItemFlag.ItemIsEnabled):
                continue
            yield i, id_item

    def _confirm_dlcdata_unlock(self, id_item) -> bool:
        """DLC-only (ASSella) mode: warn once before unlocking a DLC that has no depot."""
        if not getattr(self, "_dlc_only_mode", False) or getattr(self, "_is_atom_mode", False):
            return True
        if not bool(id_item.data(Qt.ItemDataRole.UserRole + 21)):  # not a DlcData row
            return True
        if getattr(self, "_dlcdata_warning_ok", False):
            return True
        from ui.dialogs.themed_message_box import ThemedMessageBox

        reply = ThemedMessageBox.warning(
            self,
            "Unlock DLC",
            "SLSsteam auto unlocks all the DLCs for all the games you own. "
            "You only need to enable this if the DLC is not showing up, there are more than 64 DLCs, "
            "or if you are sure about this.",
            ThemedMessageBox.StandardButton.Ok | ThemedMessageBox.StandardButton.Cancel,
            ThemedMessageBox.StandardButton.Cancel,
        )
        if reply == ThemedMessageBox.StandardButton.Ok:
            self._dlcdata_warning_ok = True
            return True
        return False

    def _toggle_all_checkboxes(self, check=True):
        rows = list(self._selectable_rows())  # one walk for the confirm pass and the ticking
        if check:
            for _i, it in rows:
                if it.data(Qt.ItemDataRole.UserRole + 21) and it.checkState() != Qt.CheckState.Checked:
                    if not self._confirm_dlcdata_unlock(it):
                        return
                    break
            if any(
                it.data(Qt.ItemDataRole.UserRole + 25) and it.checkState() != Qt.CheckState.Checked
                for _i, it in rows
            ):
                from ui.dialogs.themed_message_box import confirm_steam_owned_override
                if not confirm_steam_owned_override(self):
                    return
        self._user_interacted = True
        self._has_saved_selection = True
        state = Qt.CheckState.Checked if check else Qt.CheckState.Unchecked
        self.table_widget.blockSignals(True)
        for i, id_item in rows:
            id_item.setCheckState(state)
        self.table_widget.blockSignals(False)

        if hasattr(self, "edition_button"):
            self.edition_button.setText("Custom ▾")

        self.anchor_row = -1
        self._update_table_headers()

    def _on_smart_select_clicked(self):
        """Overwrites user selection with the depots Steam normally installs from package info / appcache."""
        self._user_interacted = True
        self._has_saved_selection = True
        self._apply_depot_checks(selection_policy.recommended_depots(self.app_id, self.depots, platform="linux"))

    def _select_platform(self, platform: str, *, preserve_hidden_checked: bool = False):
        """Smart select depots matching a platform, including shared depots and filtering out bonus media/32-bit."""
        self._user_interacted = True
        self._has_saved_selection = True
        plat = "macos" if str(platform or "").lower() == "macosx" else str(platform or "").lower()
        if plat in ("macos", "android"):
            # The Windows/Linux recommender maps every other target onto
            # Windows, so a macOS/Android choice is matched directly here:
            # real rows whose platforms include it (shared included), never
            # bonus/media depots, never Steam-owned rows (those stay put).
            from ui.dialogs.depot_selection.rules import is_bonus_or_media_depot
            from utils.depot_platforms import depot_matches_platform

            wanted = set()
            for i in range(self.table_widget.rowCount()):
                id_item = self.table_widget.item(i, 0)
                if id_item is None:
                    continue
                role = id_item.data(Qt.ItemDataRole.UserRole + 2)
                if role not in ("normal", "hidden_depot"):
                    continue
                if not (id_item.flags() & Qt.ItemFlag.ItemIsEnabled):
                    continue
                if id_item.data(Qt.ItemDataRole.UserRole + 25):
                    continue
                depot_id = str(id_item.data(Qt.ItemDataRole.UserRole))
                data = selection_policy.depot_data(self.depots, depot_id)
                if is_bonus_or_media_depot(data):
                    continue
                if depot_matches_platform(data, plat):
                    wanted.add(depot_id)
            self._apply_depot_checks(wanted, preserve_hidden_checked=preserve_hidden_checked)
            return
        self._apply_depot_checks(
            selection_policy.recommended_depots(self.app_id, self.depots, platform=plat, use_steam=False),
            preserve_hidden_checked=preserve_hidden_checked,
        )

    def _covered_depot_ids(self) -> set:
        """Depot IDs already owned/excluded (e.g. Steam-owned base or DLC rows)."""
        covered = set()
        for i in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(i, 0)
            if id_item is None:
                continue
            if id_item.data(Qt.ItemDataRole.UserRole + 25):
                did = str(id_item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if did:
                    covered.add(did)
        return covered

    def _show_edition_menu(self):
        """Displays drop-up/down menu of available editions grouped by OS if multiple exist."""
        from utils.edition_helpers import (
            get_available_platforms,
            resolve_multi_platform_editions,
        )

        if not hasattr(self, "_available_platforms") or not self._available_platforms:
            self._available_platforms = get_available_platforms(self.depots, self.app_id, allow_network=False)
        if not getattr(self, "_multi_platform_editions", None):
            # Offline editions answer in milliseconds; the store tiers are
            # already on their way from `_start_edition_prefetch`.
            self._multi_platform_editions = resolve_multi_platform_editions(
                self.app_id, self.depots, include_store=False, allow_network=False
            )
        self._start_edition_prefetch()

        covered = self._covered_depot_ids() if getattr(self, "_dlc_only_mode", False) else None
        groups = selection_policy.edition_menu(
            self._available_platforms,
            self._multi_platform_editions,
            self.get_selected_depots(),
            covered_ids=covered,
        )

        from ui.dialogs.depot_selection.edition_popup import EditionPopup
        accent_color = getattr(self, "accent_color", "#6c5ce7")
        popup = EditionPopup(
            self,
            groups=groups,
            accent_color=accent_color,
            on_selected=self._apply_edition_selection,
        )

        def _on_closed():
            self._edition_menu_open = False
            self._edition_menu = None
            if getattr(self, "_reopen_edition_menu", False):
                self._reopen_edition_menu = False
                QTimer.singleShot(0, self._show_edition_menu)

        popup.destroyed.connect(_on_closed)
        self._edition_menu = popup
        self._edition_menu_open = True
        popup.show_at(self.edition_button)

    def _start_edition_prefetch(self) -> None:
        """Ask the store for its edition tiers once, off the UI thread."""
        from utils.kuroko.categories import Category, is_category_masked

        if is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        ):
            # Optional store tiers stay local-only under a masked
            # third-party category: the offline editions resolved at
            # build time are the menu.
            return
        if getattr(self, "_edition_prefetch_started", False):
            return
        if getattr(self, "_editions_store_ready", False):
            return
        self._edition_prefetch_started = True
        thread = _EditionResolveThread(self.app_id, self.depots)
        thread.resolved.connect(self._on_editions_resolved)
        thread.finished.connect(lambda: _LIVE_EDITION_THREADS.discard(thread))
        _LIVE_EDITION_THREADS.add(thread)
        thread.start()

    def _on_editions_resolved(self, editions: dict) -> None:
        """Take the store tiers once the background lookup answers."""
        if not editions:
            return
        self._multi_platform_editions = editions
        self._editions_with_store = True
        self._editions_store_ready = True
        try:
            from utils.edition_helpers import get_available_platforms
            self._available_platforms = get_available_platforms(self.depots, self.app_id, allow_network=False)
        except Exception as e:
            logger.debug(f"[DepotSelection] platform list could not be re-derived for {self.app_id}: {e}")
        if getattr(self, "_edition_menu_open", False) and getattr(self, "_edition_menu", None) is not None:
            # Rebuild the open menu so the store tiers show up without a second click.
            self._reopen_edition_menu = True
            self._edition_menu.close()

    def _apply_edition_selection(self, edition: dict):
        """Apply the chosen edition to the depot checkboxes."""
        self._user_interacted = True
        self._has_saved_selection = True

        multi_platform = bool(getattr(self, "_available_platforms", None)) and len(self._available_platforms) > 1
        if hasattr(self, "edition_button"):
            self.edition_button.setText(
                selection_policy.edition_button_text(edition, multi_platform=multi_platform)
            )
            self.edition_button.setToolTip(selection_policy.edition_button_tooltip(edition))

        target_ids = {str(d) for d in edition.get("depot_ids", set())}
        if getattr(self, "_dlc_only_mode", False):
            from utils.dlc_helpers import is_dlc_depot, is_base_game_main_depot
            covered = self._covered_depot_ids()
            filtered = set()
            for did in target_ids:
                if did in covered:
                    continue
                d_data = self.depots.get(did) or self.depots.get(int(did) if did.isdigit() else 0) or {}
                desc = str(d_data.get("desc") or d_data.get("name") or "")
                if is_dlc_depot(did, desc=desc, base_appid=str(self.app_id), depot_meta=d_data) and not is_base_game_main_depot(did, desc, str(self.app_id)):
                    filtered.add(did)
            target_ids = filtered

        self._apply_depot_checks(target_ids)

    def _select_baseline_depots(self):
        """Legacy helper for selecting standard/baseline edition."""
        if hasattr(self, "_available_editions"):
            for ed in self._available_editions:
                if ed.get("id") == "standard":
                    self._apply_edition_selection(ed)
                    return
        self._on_smart_select_clicked()

    def _refresh_dlc_only_style(self) -> None:
        """Update the DLC Only button style to reflect its on/off state."""
        if getattr(self, "_dlc_only_btn", None) is None:
            return
        if not self._dlc_only_btn.isEnabled():
            self._dlc_only_btn.setStyleSheet("""
                QPushButton {
                    background-color: rgba(255, 255, 255, 0.03) !important;
                    color: rgba(255, 255, 255, 0.25) !important;
                    border: 1px solid rgba(255, 255, 255, 0.06) !important;
                    border-radius: 4px;
                    padding: 4px 10px;
                }
            """)
            return

        active = self._dlc_only_btn.isChecked()
        from utils.color_utils import get_best_foreground_color
        if active:
            # Active state: Solid accent background with high-contrast text color
            text_hex = get_best_foreground_color(self.accent_color, dark_color="#121214", light_color="#FFFFFF")
            self._dlc_only_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {self.accent_color} !important;
                    color: {text_hex} !important;
                    border: 1px solid {self.accent_color} !important;
                    border-radius: 4px;
                    padding: 4px 10px;
                    font-weight: bold;
                }}
            """)
        else:
            # Inverted / outline style: Transparent background, accent hover
            self._dlc_only_btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: transparent;
                    color: rgba(255, 255, 255, 0.6);
                    border: 1px solid rgba(255, 255, 255, 0.15);
                    border-radius: 4px;
                    padding: 4px 10px;
                }}
                QPushButton:hover {{
                    border-color: {self.accent_color};
                    color: {self.accent_color};
                }}
            """)

    def _on_dlc_only_toggled(self) -> None:
        """Toggle DLC Only mode, show 3-second lockout warning, and auto-select DLC depots."""
        if getattr(self, "_dlc_only_btn", None) is None:
            return
        new_state = self._dlc_only_btn.isChecked()
        if new_state:
            try:
                warn_fn = show_dlc_mode_warning
                if warn_fn is None:
                    try:
                        from ui.dialogs.dlc_warning_dialog import show_dlc_mode_warning as warn_fn
                    except ImportError:
                        warn_fn = None
                if warn_fn:
                    warn_fn(self)
            except Exception as e:
                logger.warning(f"DLC warning dialog error: {e}")

        self._dlc_only_mode = new_state
        self._refresh_dlc_only_style()
        if self._settings:
            self._settings.setValue(f"dlc_only_mode/{self.app_id}", self._dlc_only_mode)
            if new_state:
                self._settings.setValue(
                    f"dlc_mode_source/{self.app_id}",
                    "native" if getattr(self, "_is_atom_mode", False) else "assella",
                )

        if self._dlc_only_mode:
            self._start_enrichment_async(force=True)
            if not getattr(self, "_has_saved_selection", False) and not getattr(self, "_user_interacted", False):
                self._apply_dlc_auto_selection()
        else:
            self._select_platform("windows")
