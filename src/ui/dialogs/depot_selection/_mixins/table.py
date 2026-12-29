"""Rendering of the depot table: row population, row labels and sizes,
column headers, the hidden-depot expander and the hidden-depot filter."""

import logging
import re

from PyQt6.QtCore import Qt

from PyQt6.QtGui import QColor, QPalette

from PyQt6.QtWidgets import QTableWidgetItem

from ui.dialogs.depot_selection import depot_metadata
from ui.dialogs.depot_selection.items import (
    ConfigTableWidgetItem,
    NumericTableWidgetItem,
)
from ui.dialogs.depot_selection.rules import (
    _depot_is_android,
    _depot_is_macos,
    format_size,
    get_smart_default_depots,
)
from utils.depot_platforms import ALL_PLATFORMS, platforms_for_depot
from utils.dlc_helpers import is_dlc_depot, is_base_game_main_depot

logger = logging.getLogger(__name__)


class DepotTableMixin:
    """Fills and re-labels the depot table, and owns the hidden-depot expander."""

    def _on_show_hidden_toggled(self, checked: bool):
        self._show_hidden_depots = checked
        if hasattr(self, "_settings") and self._settings:
            self._settings.setValue("show_hidden_depots_in_selector", checked)
        self.selected_depots = self.get_selected_depots()
        self._populate_table()

    def _has_native_linux_depots(self) -> bool:
        """Check if any depot explicitly targets Linux."""
        all_depot_dicts = []
        if isinstance(self.depots, dict):
            all_depot_dicts.extend(self.depots.values())
        if hasattr(self, "missing_depots_info") and isinstance(self.missing_depots_info, dict):
            all_depot_dicts.extend(self.missing_depots_info.values())
        for d_data in all_depot_dicts:
            if not isinstance(d_data, dict) or _depot_is_macos(d_data) or _depot_is_android(d_data):
                continue
            plats = platforms_for_depot(d_data)
            if plats != ALL_PLATFORMS and "linux" in plats and "windows" not in plats:
                return True
        return False

    def _build_config_text(self, d_id, d_data, is_first=False) -> str:
        original_desc = d_data.get("desc") or d_data.get("name") or ""
        for p in ("[Checking]", "[Missing]", "[Recovered]", "[No Key]", "[Key Ready]", "[Unavailable]", "[Missing from Hubcap]", "[Unavailable on Hubcap (404)]"):
            original_desc = original_desc.replace(p, "").strip()
        original_desc = re.sub(
            r"\s*-\s*Depot\s*" + re.escape(str(d_id)),
            "",
            original_desc,
            flags=re.IGNORECASE,
        )
        tags = ""
        base_desc = original_desc.strip()
        tags_match = re.match(r"^((?:\[.*?]\s*)*)(.*)", original_desc)
        if tags_match:
            tags = tags_match.group(1).strip()
            base_desc = tags_match.group(2).strip()

        d_name = str(d_data.get("name") or "").strip()
        clean_d_name = re.sub(r"\b(windows|linux|macos|64-bit|32-bit|x64|x86)\b", "", d_name, flags=re.IGNORECASE).strip()
        clean_d_name = re.sub(r"^\[.*?\]\s*", "", clean_d_name).strip()

        clean_base = re.sub(r"\b(windows|linux|macos|64-bit|32-bit|x64|x86)\b", "", base_desc, flags=re.IGNORECASE).strip()
        clean_base = re.sub(r"^\[.*?\]\s*", "", clean_base).strip()

        is_base_generic = not clean_base or bool(re.match(r"^(?:Depot|DLC)\s*\d+$", clean_base, re.IGNORECASE))
        is_d_generic = not clean_d_name or bool(re.match(r"^(?:Depot|DLC)\s*\d+$", clean_d_name, re.IGNORECASE))

        if not is_d_generic and (is_base_generic or len(clean_d_name) > len(clean_base)):
            final_desc = d_name
        elif not is_base_generic:
            final_desc = base_desc
        elif d_name and not is_d_generic:
            final_desc = d_name
        elif base_desc:
            final_desc = base_desc
        else:
            final_desc = f"Depot {d_id}"

        if not d_data.get("osarch"):
            try:
                e_map = getattr(self, "_enrichment_cache", None)
                if e_map is None:
                    from managers.db_manager import DatabaseManager
                    e_map = DatabaseManager().get_depot_enrichments(str(self.app_id))
                if str(d_id) in e_map and e_map[str(d_id)].get("osarch"):
                    d_data["osarch"] = e_map[str(d_id)]["osarch"]
            except Exception as _silent_err:
                logger.debug("[table] _build_config_text: ignored %s", _silent_err, exc_info=False)

        from utils.depot_tag_helpers import format_depot_row_label, get_os_icon
        os_icon = get_os_icon(d_data.get("oslist"))
        cfg_text = format_depot_row_label(
            str(d_id),
            d_data,
            final_desc,
            has_os_icon=bool(os_icon),
            show_os_badge=False,
            base_appid=str(self.app_id),
        )
        return cfg_text

    def _populate_table(self):
        self.table_widget.setUpdatesEnabled(False)
        try:
            self._do_populate_table()
        finally:
            self.table_widget.setUpdatesEnabled(True)

    def _schedule_release_state_check(self, catalog_ids, enrichments) -> None:
        """Verify never-checked DLC release states once per dialog, then repopulate.

        Older caches defaulted DLCs Steam does not publish to "released"; this
        asks PICS (and the Store, capped) off the UI thread.
        """
        if getattr(self, "_release_check_started", False):
            return
        from utils.kuroko.categories import Category, is_category_masked

        if is_category_masked(
            Category.THIRD_PARTY, settings=getattr(self, "_settings", None)
        ):
            # Release-state verification needs live PICS/Store lookups:
            # under a masked third-party category the scheduler never
            # starts (no thread, no network); rows keep their locally
            # cached release-state UI exactly as-is.
            return
        unverified = [
            d for d in catalog_ids
            if d.isdigit() and d != str(self.app_id) and not (enrichments.get(d) or {}).get("release_src")
        ]
        if not unverified:
            return
        self._release_check_started = True
        names = {str(k): str(v) for k, v in (getattr(self, "dlc_catalog", {}) or {}).items()}
        app_id = str(self.app_id)

        def _worker():
            try:
                from core.steam_api import resolve_dlc_release_states
                from managers.db_manager import DatabaseManager
                from utils.main_thread import post_to_main_thread
                states = resolve_dlc_release_states(unverified)
                if not states:
                    return
                DatabaseManager().update_release_states(app_id, states, names)
                if any(st in ("prerelease", "unpublished") for st, _src in states.values()):
                    def _repopulate():
                        try:
                            self._populate_table()
                        except RuntimeError as _silent_err:
                            logger.debug("[table] _schedule_release_state_check: ignored %s", _silent_err, exc_info=False)
                    post_to_main_thread(_repopulate)
            except Exception as e:
                logger.debug(f"[DepotSelection] Release state verification failed: {e}")

        import threading
        threading.Thread(target=_worker, daemon=True).start()

    def _do_populate_table(self):
        self.table_widget.setSortingEnabled(False)
        self.table_widget.clearContents()

        def get_sort_key(depot_item):
            _depot_id, data = depot_item

            plats = platforms_for_depot(data)
            has_win = "windows" in plats
            has_lin = "linux" in plats
            has_mac = "macos" in plats
            is_multi = len(plats) >= 2

            # Common / multi-OS depots get priority 0 (top of list)
            if is_multi or plats == ALL_PLATFORMS:
                os_priority = 0
            elif has_win and not has_lin:
                os_priority = 1
            elif has_lin and not has_win:
                os_priority = 2
            elif has_mac:
                os_priority = 5
            else:
                os_priority = 4

            desc_str = data.get("desc", "").lower()
            lang_val = data.get("language")

            lang_priority = 3
            lang_sort_key = lang_val.lower() if lang_val else "zzzz"

            is_no_language = (
                lang_val is None
                and "english" not in desc_str
                and "japanese" not in desc_str
            )

            if "english" in desc_str:
                lang_priority = 1
                lang_sort_key = lang_val.lower() if lang_val else "english"
            elif is_no_language:
                lang_priority = 1
                lang_sort_key = "english"
            elif "japanese" in desc_str:
                lang_priority = 2
                lang_sort_key = "japanese"

            depot_num = int(_depot_id) if str(_depot_id).isdigit() else 999999999
            final_key = (os_priority, lang_priority, lang_sort_key, depot_num)
            return final_key

        sorted_depots = sorted(self.depots.items(), key=get_sort_key)

        # Separate depots into active (displayed) vs hidden (expandable)
        active_depots = []
        hidden_depots = []

        for depot_id, depot_data in sorted_depots:
            is_hidden = False
            if self._hide_macos and _depot_is_macos(depot_data):
                is_hidden = True
            elif self._hide_android and _depot_is_android(depot_data):
                is_hidden = True
            elif getattr(self, "_filter_soundtracks", True):
                desc_l = (depot_data.get("desc") or "").lower()
                name_l = (depot_data.get("name") or "").lower()
                if "soundtrack" in desc_l or "soundtrack" in name_l or "[ost]" in desc_l or " ost" in desc_l:
                    is_hidden = True
            if not is_hidden and getattr(self, "_hide_artbooks", True):
                desc_l = (depot_data.get("desc") or "").lower()
                name_l = (depot_data.get("name") or "").lower()
                if "artbook" in desc_l or "artbook" in name_l or "wallpaper" in desc_l or "extra content" in desc_l:
                    is_hidden = True
            if not is_hidden and getattr(self, "_hide_demos", True):
                desc_l = (depot_data.get("desc") or "").lower()
                name_l = (depot_data.get("name") or "").lower()
                if "demo" in desc_l or "trial" in desc_l or "playtest" in desc_l:
                    is_hidden = True
            if not is_hidden and getattr(self, "_hide_tools", True):
                desc_l = (depot_data.get("desc") or "").lower()
                name_l = (depot_data.get("name") or "").lower()
                if "dedicated server" in desc_l or "editor" in desc_l or "sdk" in desc_l or " tool" in desc_l:
                    is_hidden = True

            if is_hidden:
                hidden_depots.append((depot_id, depot_data))
            else:
                active_depots.append((depot_id, depot_data))

        # Fallback if all depots were filtered out
        if not active_depots and hidden_depots:
            active_depots = hidden_depots
            hidden_depots = []

        # Determine initial selection: default to highest Complete Edition for target OS
        if self.selected_depots is not None:
            pre_selected_set = set(str(d) for d in self.selected_depots)
        else:
            _op = getattr(self, "_operation", None)
            _is_configure = (
                str(getattr(_op, "value", _op) or "").strip().lower() == "configure"
                or str(getattr(_op, "name", "") or "").strip().lower() == "configure"
            )
            _supported = getattr(self, "_supported_platforms", None)

            def _dlc_only_set():
                out = set()
                for did, d_data in self.depots.items():
                    d_data = d_data if isinstance(d_data, dict) else {}
                    desc = str(d_data.get("desc") or d_data.get("name") or "")
                    if is_dlc_depot(did, desc=desc, base_appid=str(self.app_id), depot_meta=d_data) and not is_base_game_main_depot(did, desc, str(self.app_id)):
                        out.add(str(did))
                return out

            try:
                from utils.edition_helpers import (
                    get_available_platforms,
                    get_default_platform,
                    resolve_multi_platform_editions,
                )
                self._available_platforms = get_available_platforms(self.depots, self.app_id, allow_network=False)
                self._default_platform = get_default_platform(
                    self.depots, self.app_id, allow_network=False,
                    supported_platforms=_supported,
                )
                self._multi_platform_editions = resolve_multi_platform_editions(
                    self.app_id, self.depots, include_store=False, allow_network=False
                )

                default_eds = self._multi_platform_editions.get(self._default_platform, [])
                highest_ed = default_eds[0] if default_eds else None
                if getattr(self, "_dlc_only_mode", False):
                    pre_selected_set = _dlc_only_set()
                elif _is_configure:
                    # Tools > Configure: a saved selection was already handled
                    # above (selected_depots is None here means none is saved);
                    # never overwrite it with Steam defaults.
                    pre_selected_set = set()
                elif getattr(self, "_is_atom_mode", False):
                    if highest_ed and highest_ed.get("depot_ids"):
                        pre_selected_set = set(highest_ed["depot_ids"])
                    else:
                        pre_selected_set = set(get_smart_default_depots(self.depots, target_platform=self._default_platform))
                else:
                    _rec = []
                    try:
                        from ui.dialogs.depot_selection import selection_policy

                        _rec = selection_policy.recommended_depots(
                            self.app_id, self.depots,
                            platform=self._default_platform, use_steam=True,
                        )
                    except Exception as _rec_err:
                        logger.debug(f"[DepotSelection] Steam recommended lookup failed: {_rec_err}")
                    if _rec:
                        pre_selected_set = {str(d) for d in _rec}
                    elif highest_ed and highest_ed.get("depot_ids"):
                        pre_selected_set = set(highest_ed["depot_ids"])
                    else:
                        pre_selected_set = set(get_smart_default_depots(self.depots, target_platform=self._default_platform))

                if (
                    not _is_configure
                    and highest_ed and highest_ed.get("depot_ids")
                    and hasattr(self, "edition_button")
                ):
                    short = highest_ed.get("short_name", "Edition")
                    if len(self._available_platforms) > 1:
                        plat_prefix = "Linux: " if self._default_platform == "linux" else "Win: "
                        self.edition_button.setText(f"{plat_prefix}{short} ▾")
                    else:
                        self.edition_button.setText(f"{short} ▾")
            except Exception as _e:
                logger.debug(f"[DepotSelection] Complete edition initial lookup failed: {_e}")
                if getattr(self, "_dlc_only_mode", False):
                    pre_selected_set = _dlc_only_set()
                elif _is_configure:
                    pre_selected_set = set()
                else:
                    # Smart defaults for this game's platforms: reuse the
                    # resolved default platform when the failure came later
                    # than its resolution, else re-resolve it (which already
                    # falls back to Windows when there is no Linux depot).
                    _target = getattr(self, "_default_platform", "")
                    if _target not in ("linux", "windows"):
                        try:
                            from utils.edition_helpers import get_default_platform

                            _target = get_default_platform(
                                self.depots, self.app_id, allow_network=False,
                                supported_platforms=_supported,
                            )
                        except (KeyboardInterrupt, SystemExit):
                            raise
                        except BaseException as _platform_err:
                            logger.debug(
                                f"[DepotSelection] default platform re-resolution failed: {_platform_err!r}"
                            )
                            _target = "linux" if self._has_native_linux_depots() else "windows"
                    pre_selected_set = set(
                        get_smart_default_depots(self.depots, target_platform=_target)
                    )

        # The classic view keeps hidden depots behind its expander, and only
        # when the show-hidden setting asks for them. The modern content view
        # (_modern_content_view, set before super().__init__) always carries
        # the rows so its Advanced page can show them with their real source
        # row mapping; its content page filters them out itself.
        include_hidden = bool(hidden_depots) and (
            getattr(self, "_show_hidden_depots", False)
            or getattr(self, "_modern_content_view", False)
        )

        # Collect depotless DLCs, unreleased DLCs, and missing key content depots from dlc_catalog
        from managers.db_manager import DatabaseManager
        from core.hubcap_key_index import get_index, STATE_AVAILABLE
        key_index = get_index(allow_network=False)
        db_mgr = DatabaseManager()
        cached_enrichments = db_mgr.get_depot_enrichments(str(self.app_id)) or {}
        cached_app_info = db_mgr.get_app_info(str(self.app_id)) or {}
        app_depots = (cached_app_info.get("depots") or {}) if isinstance(cached_app_info, dict) else {}

        from utils.release_gate import ReleaseGate, UNRELEASED_TAG, unreleased_tooltip
        from core.hubcap_key_index import STATE_PENDING
        # Gate 1 = Steam release state, gate 2 = Hubcap availability (see utils.release_gate)
        gate = ReleaseGate(
            str(self.app_id), enrichments=cached_enrichments, app_depots=app_depots,
            db=db_mgr, key_index=key_index,
        )

        self._schedule_release_state_check(catalog_ids=[
            str(k).strip() for k in (getattr(self, "dlc_catalog", {}) or {}).keys()
        ], enrichments=cached_enrichments)

        depotless_dlcs = []
        unreleased_dlcs = []
        catalog = getattr(self, "dlc_catalog", {}) or {}
        active_dids = {str(d[0]) for d in active_depots}
        active_dlc_apps = set()
        for _did, _ddata in active_depots:
            if isinstance(_ddata, dict):
                cand = str(_ddata.get("dlcappid") or "").strip()
                if cand and cand != str(self.app_id):
                    active_dlc_apps.add(cand)

        missing_set = set(str(d) for d in self.missing_hubcap_depots)

        for dlc_id, dlc_name in catalog.items():
            dlc_id_str = str(dlc_id).strip()
            if not dlc_id_str.isdigit() or dlc_id_str == str(self.app_id):
                continue

            # Gate 1: Unreleased DLC (prerelease). Listed, but locked; its content
            # depots are shown as unreleased too (see the active / missing tiers).
            if gate.is_unreleased(dlc_id_str, is_dlc_app=True):
                unreleased_dlcs.append((dlc_id_str, str(dlc_name or f"DLC {dlc_id_str}")))
                continue

            # Check 2: Content DLC with depots on Steam
            linked_content_depots = []
            for did_cand, ddata in app_depots.items():
                if not isinstance(ddata, dict):
                    continue
                did_cand_str = str(did_cand)
                mapped_dlc = str(ddata.get("dlcappid") or "").strip()
                if mapped_dlc == dlc_id_str or (did_cand_str == dlc_id_str and ddata.get("is_dlc")):
                    raw_sz = ddata.get("size") or ddata.get("download")
                    has_manifest = bool(ddata.get("manifest_id") or ddata.get("manifests"))
                    is_real_content = (raw_sz and str(raw_sz).isdigit() and int(raw_sz) > 0) or has_manifest or (did_cand_str != dlc_id_str)
                    if is_real_content:
                        linked_content_depots.append((did_cand_str, ddata))

            if linked_content_depots:
                has_active = any(d[0] in active_dids for d in linked_content_depots)
                if has_active:
                    continue  # DLC content is covered in active_depots

                # None of the content depots are active: track them in missing_hubcap_depots
                for did_cand_str, ddata in linked_content_depots:
                    if did_cand_str not in missing_set:
                        self.missing_hubcap_depots.append(did_cand_str)
                        missing_set.add(did_cand_str)
                    if did_cand_str not in self.missing_depots_info:
                        has_key = key_index.loaded and (key_index.state(did_cand_str) == STATE_AVAILABLE)
                        self.missing_depots_info[did_cand_str] = {
                            "name": ddata.get("name") or str(dlc_name or f"DLC {dlc_id_str}"),
                            "size": ddata.get("size", 0),
                            "hubcap_status": "missing_key" if not has_key else "missing_manifest",
                            "dlcappid": dlc_id_str,
                            "oslist": ddata.get("oslist"),
                        }
                # STRICT GUARD: Never downgrade content DLC to depotless DlcData!
                continue

            # Check 3: True Depotless DLC
            if dlc_id_str not in active_dids and dlc_id_str not in active_dlc_apps and dlc_id_str not in missing_set:
                depotless_dlcs.append((dlc_id_str, str(dlc_name or f"DLC {dlc_id_str}")))

        total_rows = len(active_depots) + len(depotless_dlcs) + len(unreleased_dlcs) + len(self.missing_hubcap_depots)
        if include_hidden:
            total_rows += 1 + len(hidden_depots)
        self.table_widget.setRowCount(total_rows)

        row_idx = 0
        is_first_depot = True
        darker_grey = QColor(135, 135, 135)
        is_dlc_mode = getattr(self, "_dlc_only_mode", False)
        steam_owned = getattr(self, "_steam_owned_dlcs", set()) or set()
        injected_dlcs = getattr(self, "_injected_dlcs", set()) or set()

        def _classify_row(depot_id, depot_data, desc):
            is_dlc = is_dlc_depot(depot_id, desc=desc, base_appid=str(self.app_id), depot_meta=depot_data)
            dlc_cand = str(depot_data.get("dlcappid") or ("" if not is_dlc else depot_id)).strip()
            if dlc_cand == str(self.app_id):
                dlc_cand = ""
            is_base = is_base_game_main_depot(depot_id, desc, str(self.app_id)) or (not is_dlc and not dlc_cand)
            is_dlc_base = bool(is_dlc_mode and is_base)
            is_steam_owned = (
                is_dlc_base
                or (is_base_owned and is_base)
                or (dlc_cand and dlc_cand in steam_owned)
                or (str(depot_id) in steam_owned)
            )
            is_injected = (
                (dlc_cand and dlc_cand in injected_dlcs)
                or (str(depot_id) in injected_dlcs)
            )
            is_depot_unreleased = (
                str(depot_data.get("releasestate") or "").lower() == "prerelease"
                or gate.is_unreleased(str(depot_id))
                or bool(dlc_cand and gate.is_unreleased(dlc_cand, is_dlc_app=True))
            )
            return dlc_cand, is_base, is_dlc_base, is_steam_owned, is_injected, is_depot_unreleased

        # 1. Tier 0: Populate Active Depots
        for depot_id, depot_data in active_depots:
            config_text = self._build_config_text(depot_id, depot_data, is_first=is_first_depot)
            is_first_depot = False

            size_str = ""
            if not depot_data.get("size") and isinstance(depot_data.get("manifests"), dict):
                manifests = depot_data["manifests"]
                b_entry = manifests.get(self.branch) or manifests.get("public")
                if isinstance(b_entry, dict):
                    raw_fb = b_entry.get("size") or b_entry.get("download")
                    if raw_fb:
                        depot_data["size"] = raw_fb

            if depot_data.get("size"):
                try:
                    size_bytes = int(depot_data["size"])
                    size_str = format_size(size_bytes)
                except (ValueError, TypeError):
                    size_str = "0.00 B"
            elif depot_data.get("size_str"):
                size_str = depot_data["size_str"]

            is_base_owned = getattr(self, "_is_base_owned", False)
            dlc_cand, is_base, is_dlc_base, is_steam_owned, is_injected, is_depot_unreleased = _classify_row(
                depot_id, depot_data, config_text
            )

            id_val = int(depot_id) if str(depot_id).isdigit() else 0
            id_item = NumericTableWidgetItem(str(depot_id), id_val, tier=0)
            id_item.setData(Qt.ItemDataRole.UserRole, str(depot_id))
            id_item.setData(Qt.ItemDataRole.UserRole + 1, dlc_cand if dlc_cand else str(depot_id))
            id_item.setData(Qt.ItemDataRole.UserRole + 2, "normal")
            id_item.setData(Qt.ItemDataRole.UserRole + 21, False)
            id_item.setData(Qt.ItemDataRole.UserRole + 22, [str(depot_id)])

            if is_depot_unreleased:
                status_key = "unreleased"
            elif is_steam_owned:
                status_key = "owned"
            elif is_injected:
                status_key = "injected"
            else:
                status_key = "missing"
            id_item.setData(Qt.ItemDataRole.UserRole + 20, status_key)

            owned_tip = (
                "ASSella suspects this depot is part of the base game (excluded by default in DLC-Only Mode). "
                "Toggle only if you do not own it on Steam."
                if is_dlc_base
                else "ASSella suspects this depot is owned on Steam. Toggle only if you do not own it on Steam."
            )

            if is_depot_unreleased:
                id_item.setCheckState(Qt.CheckState.Unchecked)
                id_item.setFlags(Qt.ItemFlag.NoItemFlags)
                id_item.setForeground(darker_grey)
                id_item.setToolTip(unreleased_tooltip(str(depot_id)))
            elif is_steam_owned:
                id_item.setData(Qt.ItemDataRole.UserRole + 25, True)
                is_checked = bool(
                    is_injected
                    or (self.selected_depots is not None and str(depot_id) in pre_selected_set)
                )
                id_item.setCheckState(Qt.CheckState.Checked if is_checked else Qt.CheckState.Unchecked)
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)
                id_item.setForeground(darker_grey)
                id_item.setToolTip(owned_tip)
            else:
                is_checked = True if self.is_single_depot else (str(depot_id) in pre_selected_set)
                id_item.setCheckState(Qt.CheckState.Checked if is_checked else Qt.CheckState.Unchecked)
                id_item.setFlags(id_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)

            if str(depot_id) in getattr(self, "refetched_depots", []):
                config_text = f"[Recovered]  {config_text}"
                try:
                    from managers.db_manager import DatabaseManager
                    DatabaseManager().clear_missing_hubcap_depot(str(self.app_id), str(depot_id))
                except Exception as _silent_err:
                    logger.debug("[table] _do_populate_table: ignored %s", _silent_err, exc_info=False)

            if is_depot_unreleased and not config_text.startswith("[Unreleased]"):
                config_text = f"[Unreleased]  {config_text}"
            elif is_steam_owned and not config_text.startswith("[Steam Owned]"):
                config_text = f"[Steam Owned]  {config_text}"

            config_item = ConfigTableWidgetItem(config_text, tier=0)
            if is_depot_unreleased:
                config_item.setFlags(Qt.ItemFlag.NoItemFlags)
                config_item.setForeground(darker_grey)
                u_cfg_font = config_item.font()
                u_cfg_font.setItalic(True)
                config_item.setFont(u_cfg_font)
                config_item.setToolTip(unreleased_tooltip(str(depot_id)))
            elif is_steam_owned:
                config_item.setFlags(config_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                config_item.setForeground(darker_grey)
                config_item.setToolTip(owned_tip)
                from utils.depot_tag_helpers import get_os_icon
                os_ic = get_os_icon(depot_data.get("oslist"), tint_color=darker_grey)
                if os_ic:
                    config_item.setIcon(os_ic)
            else:
                config_item.setFlags(config_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                active_tint = QColor(self.accent_color) if hasattr(self, "accent_color") and self.accent_color else self.palette().color(QPalette.ColorRole.Text)
                from utils.depot_tag_helpers import get_os_icon
                os_ic = get_os_icon(depot_data.get("oslist"), tint_color=active_tint)
                if os_ic:
                    config_item.setIcon(os_ic)

            # Col 2: Size
            size_item = NumericTableWidgetItem(size_str, int(depot_data.get("size") or 0), tier=0)
            if is_depot_unreleased:
                size_item.setFlags(Qt.ItemFlag.NoItemFlags)
                size_item.setForeground(darker_grey)
                sz_f = size_item.font()
                sz_f.setItalic(True)
                size_item.setFont(sz_f)
            elif is_steam_owned:
                size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                size_item.setForeground(darker_grey)
            else:
                size_item.setFlags(size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            self.table_widget.setItem(row_idx, 0, id_item)
            self.table_widget.setItem(row_idx, 1, config_item)
            self.table_widget.setItem(row_idx, 2, size_item)
            row_idx += 1

        # 2. Populate Depotless DLCs (DlcData)
        for dlc_app_id, dlc_title in depotless_dlcs:
            cfg_text = f"[DLC]  {dlc_title}"
            is_steam_owned = (dlc_app_id in steam_owned)
            is_injected = (dlc_app_id in injected_dlcs)

            if is_steam_owned:
                status_key = "owned"
            elif is_injected:
                status_key = "injected"
            else:
                status_key = "missing"

            did_val = int(dlc_app_id) if dlc_app_id.isdigit() else 0
            d_id_item = NumericTableWidgetItem(dlc_app_id, did_val, tier=0)
            d_id_item.setData(Qt.ItemDataRole.UserRole, dlc_app_id)
            d_id_item.setData(Qt.ItemDataRole.UserRole + 1, dlc_app_id)
            d_id_item.setData(Qt.ItemDataRole.UserRole + 2, "normal")
            d_id_item.setData(Qt.ItemDataRole.UserRole + 20, status_key)
            d_id_item.setData(Qt.ItemDataRole.UserRole + 21, True)  # Is DlcData
            d_id_item.setData(Qt.ItemDataRole.UserRole + 22, [dlc_app_id])

            cfg_text = f"[Steam Owned] [DLC]  {dlc_title}" if is_steam_owned else f"[DLC]  {dlc_title}"

            if is_steam_owned:
                d_id_item.setData(Qt.ItemDataRole.UserRole + 25, True)
                is_chk = bool(
                    is_injected
                    or (self.selected_depots is not None and dlc_app_id in pre_selected_set)
                )
                d_id_item.setCheckState(Qt.CheckState.Checked if is_chk else Qt.CheckState.Unchecked)
                d_id_item.setFlags(d_id_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)
                d_id_item.setForeground(darker_grey)
                d_id_item.setToolTip(
                    "ASSella suspects this DLC is owned on Steam. Toggle only if you do not own it on Steam."
                )
            else:
                if self.selected_depots is not None:
                    is_chk = (dlc_app_id in injected_dlcs) or (dlc_app_id in pre_selected_set)
                else:
                    is_chk = True if is_dlc_mode else ((dlc_app_id in injected_dlcs) or (dlc_app_id in pre_selected_set))
                d_id_item.setCheckState(Qt.CheckState.Checked if is_chk else Qt.CheckState.Unchecked)
                d_id_item.setFlags(d_id_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)
                d_id_item.setToolTip("Toggle DLC entitlement for SLSsteam config")

            d_cfg_item = ConfigTableWidgetItem(cfg_text, tier=0)
            if is_steam_owned:
                d_cfg_item.setFlags(d_cfg_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                d_cfg_item.setForeground(darker_grey)
                d_cfg_item.setToolTip(
                    "ASSella suspects this DLC is owned on Steam. Toggle only if you do not own it on Steam."
                )
            else:
                d_cfg_item.setFlags(d_cfg_item.flags() & ~Qt.ItemFlag.ItemIsEditable)

            d_size_item = NumericTableWidgetItem("DlcData", 0, tier=0)
            sz_font = d_size_item.font()
            sz_font.setItalic(True)
            d_size_item.setFont(sz_font)
            if is_steam_owned:
                d_size_item.setFlags(d_size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                d_size_item.setForeground(darker_grey)
            else:
                d_size_item.setFlags(d_size_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                d_size_item.setForeground(QColor(234, 179, 8))

            self.table_widget.setItem(row_idx, 0, d_id_item)
            self.table_widget.setItem(row_idx, 1, d_cfg_item)
            self.table_widget.setItem(row_idx, 2, d_size_item)
            row_idx += 1

        # 2b. Populate Unreleased DLCs (prerelease)
        for dlc_app_id, dlc_title in unreleased_dlcs:
            cfg_text = f"[Unreleased] [DLC]  {dlc_title}"
            did_val = int(dlc_app_id) if dlc_app_id.isdigit() else 0
            u_id_item = NumericTableWidgetItem(dlc_app_id, did_val, tier=1)
            u_id_item.setData(Qt.ItemDataRole.UserRole, dlc_app_id)
            u_id_item.setData(Qt.ItemDataRole.UserRole + 1, dlc_app_id)
            u_id_item.setData(Qt.ItemDataRole.UserRole + 2, "unreleased")
            u_id_item.setData(Qt.ItemDataRole.UserRole + 20, "unreleased")
            u_id_item.setData(Qt.ItemDataRole.UserRole + 21, False)
            u_id_item.setData(Qt.ItemDataRole.UserRole + 22, [dlc_app_id])
            u_id_item.setCheckState(Qt.CheckState.Unchecked)
            u_id_item.setFlags(Qt.ItemFlag.NoItemFlags)
            u_id_item.setForeground(darker_grey)
            u_tip = unreleased_tooltip(dlc_app_id, is_dlc_app=True)
            u_id_item.setToolTip(u_tip)

            u_cfg_item = ConfigTableWidgetItem(cfg_text, tier=1)
            u_cfg_item.setFlags(Qt.ItemFlag.NoItemFlags)
            u_cfg_item.setForeground(darker_grey)
            u_cfg_font = u_cfg_item.font()
            u_cfg_font.setItalic(True)
            u_cfg_item.setFont(u_cfg_font)
            u_cfg_item.setToolTip(u_tip)

            u_sz_item = NumericTableWidgetItem("Unreleased", 0, tier=1)
            u_sz_item.setFlags(Qt.ItemFlag.NoItemFlags)
            u_sz_item.setForeground(darker_grey)
            u_sz_font = u_sz_item.font()
            u_sz_font.setItalic(True)
            u_sz_item.setFont(u_sz_font)
            u_sz_item.setToolTip(u_tip)

            self.table_widget.setItem(row_idx, 0, u_id_item)
            self.table_widget.setItem(row_idx, 1, u_cfg_item)
            self.table_widget.setItem(row_idx, 2, u_sz_item)
            row_idx += 1

        # 3. Tier 1: Populate Missing Depots from Hubcap
        for did in self.missing_hubcap_depots:
            minfo = self.missing_depots_info.get(did, {})
            mname = minfo.get("name")
            mraw_size = depot_metadata.manifest_size(minfo, self.branch)
            msize_str = format_size(mraw_size) if mraw_size > 0 else "0 B"
            hubcap_status = minfo.get("hubcap_status")
            m_owner = str(minfo.get("dlcappid") or "").strip()
            # Gate 1 first: unreleased content is never reported as a Hubcap problem.
            m_unreleased = gate.is_unreleased(str(did)) or bool(
                m_owner and m_owner != str(self.app_id) and gate.is_unreleased(m_owner, is_dlc_app=True)
            )
            # Gate 2: what Hubcap has for this depot.
            h_state = None if m_unreleased else gate.hubcap_state(did)
            if m_unreleased:
                tag = UNRELEASED_TAG
                tip = unreleased_tooltip(str(did))
            elif getattr(self, "_is_checking_missing_contents", False):
                tag = "[Checking]"
                tip = f"Checking provider for depot {did}..."
            elif hubcap_status == "missing_key" and h_state == STATE_PENDING:
                tag = "[Awaiting Key]"
                tip = f"Depot {did} is released on Steam, but its AES key is still pending."
            elif hubcap_status == "missing_key":
                tag = "[No Key]"
                tip = f"Depot {did} has no AES decryption key. It cannot be downloaded or injected."
            else:
                tag = "[Missing]"
                tip = (
                    f"Depot {did} has a key, but its manifest is not in the bundle yet."
                )

            base_mcfg = self._build_config_text(did, minfo)
            mconfig_text = f"{tag}  {base_mcfg}"

            mid_val = int(did) if str(did).isdigit() else 0
            mid_item = NumericTableWidgetItem(str(did), mid_val, tier=1)
            mid_item.setData(Qt.ItemDataRole.UserRole, str(did))
            mid_item.setData(Qt.ItemDataRole.UserRole + 1, str(did))
            m_role = "unreleased" if m_unreleased else "missing"
            mid_item.setData(Qt.ItemDataRole.UserRole + 2, m_role)
            mid_item.setData(Qt.ItemDataRole.UserRole + 20, m_role)
            mid_item.setCheckState(Qt.CheckState.Unchecked)
            mid_item.setFlags(Qt.ItemFlag.NoItemFlags)
            mid_item.setForeground(darker_grey)

            mconfig_item = ConfigTableWidgetItem(mconfig_text, tier=1)
            from utils.depot_tag_helpers import get_os_icon
            m_ic = get_os_icon(minfo.get("oslist"), tint_color=darker_grey)
            if m_ic:
                mconfig_item.setIcon(m_ic)
            mconfig_item.setFlags(Qt.ItemFlag.NoItemFlags)
            mconfig_item.setForeground(darker_grey)
            cfg_font = mconfig_item.font()
            cfg_font.setItalic(True)
            mconfig_item.setFont(cfg_font)

            mid_item.setToolTip(tip)
            mconfig_item.setToolTip(tip)

            msize_item = NumericTableWidgetItem(msize_str, mraw_size, tier=1)
            msize_item.setFlags(Qt.ItemFlag.NoItemFlags)
            msize_item.setForeground(darker_grey)
            sz_font = msize_item.font()
            sz_font.setItalic(True)
            msize_item.setFont(sz_font)

            self.table_widget.setItem(row_idx, 0, mid_item)
            self.table_widget.setItem(row_idx, 1, mconfig_item)
            self.table_widget.setItem(row_idx, 2, msize_item)
            row_idx += 1

        # 4. Tier 2 & 3: Populate Hidden Depots if enabled (Expander + Hidden Rows)
        brighter_grey = QColor(195, 195, 195)
        if include_hidden:
            is_expanded = getattr(self, "_hidden_depots_expanded", False)
            exp_id = NumericTableWidgetItem("▴" if is_expanded else "▾", 0, tier=2)
            exp_id.setData(Qt.ItemDataRole.UserRole, "__expander__")
            exp_id.setData(Qt.ItemDataRole.UserRole + 2, "expander")
            exp_id.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            exp_id.setForeground(brighter_grey)
            font_id = exp_id.font()
            font_id.setBold(True)
            exp_id.setFont(font_id)

            exp_cfg = ConfigTableWidgetItem(f"Hidden Depots ({len(hidden_depots)})", tier=2)
            exp_cfg.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            exp_cfg.setForeground(brighter_grey)
            font_cfg = exp_cfg.font()
            font_cfg.setBold(True)
            exp_cfg.setFont(font_cfg)

            action_text = "[Click to collapse]" if is_expanded else "[Click to expand]"
            exp_size = NumericTableWidgetItem(action_text, 0, tier=2)
            exp_size.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            exp_size.setForeground(brighter_grey)
            font_size = exp_size.font()
            font_size.setItalic(True)
            exp_size.setFont(font_size)

            self.table_widget.setItem(row_idx, 0, exp_id)
            self.table_widget.setItem(row_idx, 1, exp_cfg)
            self.table_widget.setItem(row_idx, 2, exp_size)
            row_idx += 1

            # Hidden depot rows (Tier 3)
            is_base_owned = getattr(self, "_is_base_owned", False)
            for depot_id, depot_data in hidden_depots:
                hconfig_text = self._build_config_text(depot_id, depot_data, is_first=False)
                hsize_str = ""
                if depot_data.get("size"):
                    try:
                        hsize_bytes = int(depot_data["size"])
                        hsize_str = format_size(hsize_bytes)
                    except (ValueError, TypeError):
                        hsize_str = "0.00 B"
                elif depot_data.get("size_str"):
                    hsize_str = depot_data["size_str"]

                h_dlc_cand, _h_base, h_dlc_base, h_steam_owned, h_injected, h_unreleased = _classify_row(
                    depot_id, depot_data, hconfig_text
                )
                h_owned_tip = (
                    "ASSella suspects this depot is part of the base game (excluded by default in DLC-Only Mode). "
                    "Toggle only if you do not own it on Steam."
                    if h_dlc_base
                    else "ASSella suspects this depot is owned on Steam. Toggle only if you do not own it on Steam."
                )

                hid_val = int(depot_id) if str(depot_id).isdigit() else 0
                hid_item = NumericTableWidgetItem(str(depot_id), hid_val, tier=3)
                hid_item.setData(Qt.ItemDataRole.UserRole, str(depot_id))
                hid_item.setData(Qt.ItemDataRole.UserRole + 1, h_dlc_cand if h_dlc_cand else str(depot_id))
                hid_item.setData(Qt.ItemDataRole.UserRole + 2, "unreleased" if h_unreleased else "hidden_depot")
                if h_unreleased:
                    h_status = "unreleased"
                elif h_steam_owned:
                    h_status = "owned"
                elif h_injected:
                    h_status = "injected"
                else:
                    h_status = "missing"
                hid_item.setData(Qt.ItemDataRole.UserRole + 20, h_status)

                h_tint = darker_grey if (h_unreleased or h_steam_owned) else brighter_grey
                if h_unreleased:
                    hid_item.setCheckState(Qt.CheckState.Unchecked)
                    hid_item.setFlags(Qt.ItemFlag.NoItemFlags)
                    hid_item.setForeground(darker_grey)
                    hid_item.setToolTip(unreleased_tooltip(str(depot_id)))
                    if not hconfig_text.startswith("[Unreleased]"):
                        hconfig_text = f"[Unreleased]  {hconfig_text}"
                elif h_steam_owned:
                    hid_item.setData(Qt.ItemDataRole.UserRole + 25, True)
                    is_h_checked = bool(
                        h_injected
                        or (self.selected_depots is not None and str(depot_id) in pre_selected_set)
                    )
                    hid_item.setCheckState(Qt.CheckState.Checked if is_h_checked else Qt.CheckState.Unchecked)
                    hid_item.setFlags(hid_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)
                    hid_item.setForeground(darker_grey)
                    hid_item.setToolTip(h_owned_tip)
                    if not hconfig_text.startswith("[Steam Owned]"):
                        hconfig_text = f"[Steam Owned]  {hconfig_text}"
                else:
                    is_h_checked = str(depot_id) in pre_selected_set
                    hid_item.setCheckState(Qt.CheckState.Checked if is_h_checked else Qt.CheckState.Unchecked)
                    hid_item.setFlags(hid_item.flags() & ~Qt.ItemFlag.ItemIsEditable & ~Qt.ItemFlag.ItemIsUserCheckable)
                    hid_item.setForeground(brighter_grey)

                hconfig_item = ConfigTableWidgetItem(hconfig_text, tier=3)
                from utils.depot_tag_helpers import get_os_icon
                h_ic = get_os_icon(depot_data.get("oslist"), tint_color=h_tint)
                if h_ic:
                    hconfig_item.setIcon(h_ic)
                if h_unreleased:
                    hconfig_item.setFlags(Qt.ItemFlag.NoItemFlags)
                    hconfig_item.setForeground(darker_grey)
                    hu_f = hconfig_item.font()
                    hu_f.setItalic(True)
                    hconfig_item.setFont(hu_f)
                    hconfig_item.setToolTip(unreleased_tooltip(str(depot_id)))
                elif h_steam_owned:
                    hconfig_item.setFlags(hconfig_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    hconfig_item.setForeground(darker_grey)
                    hconfig_item.setToolTip(h_owned_tip)
                else:
                    hconfig_item.setFlags(hconfig_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    hconfig_item.setForeground(brighter_grey)

                hraw_size = int(depot_data.get("size") or 0)
                hsize_item = NumericTableWidgetItem(hsize_str, hraw_size, tier=3)
                if h_unreleased:
                    hsize_item.setFlags(Qt.ItemFlag.NoItemFlags)
                    hsize_item.setForeground(darker_grey)
                    hsz_f = hsize_item.font()
                    hsz_f.setItalic(True)
                    hsize_item.setFont(hsz_f)
                elif h_steam_owned:
                    hsize_item.setFlags(hsize_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    hsize_item.setForeground(darker_grey)
                else:
                    hsize_item.setFlags(hsize_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    hsize_item.setForeground(brighter_grey)

                self.table_widget.setItem(row_idx, 0, hid_item)
                self.table_widget.setItem(row_idx, 1, hconfig_item)
                self.table_widget.setItem(row_idx, 2, hsize_item)
                self.table_widget.setRowHidden(row_idx, not is_expanded)
                row_idx += 1

        self.table_widget.setRowCount(row_idx)
        self.table_widget.setSortingEnabled(False)
        self._apply_row_filtering()
        self._update_filter_counts()
        self._update_table_headers()

    def _update_filter_chips_visual(self):
        """Update active/inactive visual styling on filter chip buttons."""
        if not hasattr(self, "filter_chips") or not self.filter_chips:
            return
        active = getattr(self, "_active_filter", "all")
        for key, btn in self.filter_chips.items():
            is_active = (key == active)
            btn.setChecked(is_active)
            fg_hex, bg_hex, border_hex = self._chip_colors.get(
                key, ("#FFFFFF", "rgba(255,255,255,0.1)", "rgba(255,255,255,0.2)")
            )
            if is_active:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: {bg_hex};
                        border: 1px solid {border_hex};
                        border-radius: 13px;
                        color: {fg_hex};
                        font-size: 8pt;
                        font-weight: 600;
                        padding: 0 12px;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background-color: rgba(255, 255, 255, 0.035);
                        border: 1px solid rgba(255, 255, 255, 0.08);
                        border-radius: 13px;
                        color: rgba(255, 255, 255, 0.65);
                        font-size: 8pt;
                        padding: 0 12px;
                    }}
                    QPushButton:hover {{
                        background-color: rgba(255, 255, 255, 0.08);
                        color: {fg_hex};
                        border-color: {border_hex};
                    }}
                """)

    def _update_filter_counts(self):
        """Recalculate counts for each pill and refresh the button labels."""
        if not hasattr(self, "filter_chips") or not self.filter_chips or not hasattr(self, "table_widget"):
            return
        counts = {"all": 0, "missing": 0, "owned": 0, "injected": 0, "dlcdata": 0}

        for r in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(r, 0)
            if not id_item:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role in ("expander", "hidden_depot"):
                continue

            counts["all"] += 1
            status = id_item.data(Qt.ItemDataRole.UserRole + 20)
            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))

            if status == "missing":
                counts["missing"] += 1
            elif status == "owned":
                counts["owned"] += 1
            elif status == "injected":
                counts["injected"] += 1

            if is_depotless:
                counts["dlcdata"] += 1

        labels = {
            "all": f"All ({counts['all']})",
            "missing": f"Unowned ({counts['missing']})",
            "owned": f"Steam Owned ({counts['owned']})",
            "injected": f"Injected ({counts['injected']})",
            "dlcdata": f"DlcData ({counts['dlcdata']})",
        }

        for key, btn in self.filter_chips.items():
            btn.setText(labels.get(key, key.capitalize()))

        self._update_filter_chips_visual()

    def _on_filter_chip_clicked(self, filter_key: str):
        """Handle user clicking a filter chip."""
        self._active_filter = filter_key
        self._update_filter_chips_visual()
        self._apply_row_filtering()
        self._update_table_headers()

    def _apply_row_filtering(self):
        """Filter table row visibility based on active chip filter."""
        if not hasattr(self, "table_widget"):
            return
        active_filter = getattr(self, "_active_filter", "all")
        for r in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(r, 0)
            if not id_item:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role == "expander":
                continue
            if role == "hidden_depot":
                is_expanded = getattr(self, "_hidden_depots_expanded", False)
                self.table_widget.setRowHidden(r, not is_expanded)
                continue

            status = id_item.data(Qt.ItemDataRole.UserRole + 20)
            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))

            visible = True
            if active_filter == "all":
                visible = True
            elif active_filter == "missing":
                visible = (status == "missing")
            elif active_filter == "owned":
                visible = (status == "owned")
            elif active_filter == "injected":
                visible = (status == "injected")
            elif active_filter == "dlcdata":
                visible = is_depotless

            self.table_widget.setRowHidden(r, not visible)

    def _update_table_headers(self):
        """Updates horizontal table header labels with selected/total depot counts, DLC data counts and selected size."""
        if not hasattr(self, "table_widget") or not self.table_widget:
            return

        total_count = 0
        sel_count = 0
        total_bytes = 0
        dlcdata_total = 0
        dlcdata_sel = 0

        for r in range(self.table_widget.rowCount()):
            id_item = self.table_widget.item(r, 0)
            if not id_item:
                continue
            role = id_item.data(Qt.ItemDataRole.UserRole + 2)
            if role == "expander":
                continue

            is_depotless = bool(id_item.data(Qt.ItemDataRole.UserRole + 21))

            if not is_depotless and (id_item.flags() & Qt.ItemFlag.ItemIsEnabled):
                total_count += 1
                if id_item.checkState() == Qt.CheckState.Checked:
                    sel_count += 1
                    size_item = self.table_widget.item(r, 2)
                    if size_item and hasattr(size_item, "sort_value"):
                        total_bytes += int(size_item.sort_value or 0)

            if is_depotless and (id_item.flags() & Qt.ItemFlag.ItemIsEnabled):
                dlcdata_total += 1
                if id_item.checkState() == Qt.CheckState.Checked:
                    dlcdata_sel += 1

        if total_count > 0 and sel_count == total_count:
            hdr_state = Qt.CheckState.Checked
        else:
            hdr_state = Qt.CheckState.Unchecked

        if hasattr(self, "header_view") and self.header_view:
            # The count rides in the header label; paintSection draws the box.
            self.header_view.set_check_state_and_count(hdr_state, "")

        dlc_mode = bool(getattr(self, "_dlc_only_mode", False))
        id_header = f"DLC ID ({sel_count}/{total_count})" if dlc_mode else "Select"
        config_header = "Configuration"
        size_header = f"Size ({format_size(total_bytes)})"

        for col, text in enumerate([id_header, config_header, size_header]):
            h_item = self.table_widget.horizontalHeaderItem(col)
            if not h_item:
                h_item = QTableWidgetItem(text)
                self.table_widget.setHorizontalHeaderItem(col, h_item)
            else:
                h_item.setText(text)
            if col == 0:
                h_item.setToolTip("Click to toggle Select All / None")
            h_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.table_widget.resizeColumnToContents(2)

        summary_text = f"Selected: {sel_count} of {total_count} depots ({format_size(total_bytes)})"
        if dlcdata_sel > 0:
            summary_text += f"  •  {dlcdata_sel} DLC Data"

        if hasattr(self, "summary_lbl") and self.summary_lbl:
            self.summary_lbl.setText(summary_text)

        if hasattr(self, "status_summary_label") and self.status_summary_label:
            self.status_summary_label.setText(summary_text)

        if hasattr(self, "download_btn"):
            # The caller owns the operation wording (_operation_label, set
            # before this UI is built); AT0-M registration keeps its label.
            operation = str(getattr(self, "_operation_label", "") or "Download").strip() or "Download"
            prefix = "Register to AT0-M" if getattr(self, "_is_atom_mode", False) else operation
            # Button text only: '&&' renders one literal '&' (a single '&'
            # would become a mnemonic and show as '_'). Titles/headings that
            # reuse _operation_label keep the single '&'.
            prefix = prefix.replace("&", "&&")
            if total_count > 0:
                self.download_btn.setText(f"{prefix} ({sel_count}/{total_count})")
            else:
                self.download_btn.setText(prefix)
            self.download_btn.setEnabled(sel_count > 0 or (getattr(self, "_is_atom_mode", False) and dlcdata_sel > 0))
        if hasattr(self, "inject_btn"):
            self.inject_btn.setText(f"Inject DLC Data Only ({dlcdata_sel})")
            self.inject_btn.setEnabled(dlcdata_sel > 0)
        if hasattr(self, "move_to_atom_btn"):
            self.move_to_atom_btn.setEnabled(sel_count > 0 or dlcdata_sel > 0)

        if hasattr(self, "edition_button"):
            if not hasattr(self, "_multi_platform_editions") or not self._multi_platform_editions:
                from utils.edition_helpers import (
                    get_available_platforms,
                    resolve_multi_platform_editions,
                )
                self._available_platforms = get_available_platforms(self.depots, self.app_id, allow_network=False)
                self._multi_platform_editions = resolve_multi_platform_editions(
                    self.app_id, self.depots, include_store=False, allow_network=False
                )

            from utils.edition_helpers import match_selection_to_edition
            current_sel = set(self.get_selected_depots())
            matched = match_selection_to_edition(current_sel, self._multi_platform_editions)
            if matched:
                plat = matched.get("platform", "")
                full_name = matched.get("name") or matched.get("short_name", "Edition")
                clean_name = re.sub(r"\s*\(All DLCs\)", "", full_name, flags=re.IGNORECASE).strip()
                clean_name = re.sub(r"\s*\(Base Game Only\)", "", clean_name, flags=re.IGNORECASE).strip()

                if len(getattr(self, "_available_platforms", [])) > 1:
                    plat_prefix = "Linux: " if plat == "linux" else "Win: "
                    btn_text = f"{plat_prefix}{clean_name} ▾"
                else:
                    btn_text = f"{clean_name} ▾"

                if len(btn_text) > 42:
                    display_text = f"{btn_text[:38].rstrip()}... ▾"
                else:
                    display_text = btn_text

                self.edition_button.setText(display_text)
                self.edition_button.setToolTip(f"{plat.capitalize() + ': ' if plat else ''}{clean_name}")
            else:
                self.edition_button.setText("Custom ▾")
                self.edition_button.setToolTip("Custom depot selection")

    def _on_header_section_clicked(self, logical_index: int):
        if logical_index == 0:
            rows = list(self._selectable_rows())
            checked = sum(
                1 for _r, item in rows if item.checkState() == Qt.CheckState.Checked
            )
            all_chosen = bool(rows) and checked == len(rows)
            self._toggle_all_checkboxes(check=not all_chosen)
