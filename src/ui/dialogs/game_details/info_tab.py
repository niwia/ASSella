"""
Info tab implementation for GameDetailsDialogV2.
Handles Quick Settings Material Tiles, branches, file verification,
rollbacks, uninstallation, SLS Online, Netsock, and EOS Proxy.
"""

import os
import re
import html
import logging
import shutil
import threading
import zipfile
from pathlib import Path
from typing import Optional

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
from PyQt6.QtGui import QColor, QIcon, QIntValidator, QPalette
from PyQt6.QtWidgets import (
    QWidget,
    QLabel,
    QPushButton,
    QLineEdit,
    QFrame,
    QHBoxLayout,
    QVBoxLayout,
    QScrollArea,
    QSizePolicy,
)
from ui.dialogs.themed_message_box import ThemedMessageBox

from ui.dialogs.game_details.operations import (
    ValidateOperation,
    busy_operation_label,
    decide_validate_operation,
    is_verify_operation,
    validate_operation_label,
)
from ui.dialogs.game_details.widgets import CenteredComboBox, MaterialTile, SwitchTile
from utils.build_identity import read_acf_build, read_installed_build, stamp_installed_build
from ui.dialogs.game_details.hero_header import get_last_checked, refresh_status_line
from ui.progress_button import ProgressButton
from utils.helpers import get_base_path
from utils.steam_acf import (
    ACF_INSTALL_DIR_KEY,
    TRACKED_INSTALL_KEY,
    describe_untracked_install,
)
from utils.yaml_config_manager import (
    get_user_config_path, add_fake_app_id, remove_fake_app_id,
    get_fake_appid, is_slssteam_config_management_enabled,
)

logger = logging.getLogger(__name__)


def _adopt(layout, widget, stretch=0, alignment=0):
    """Move ``widget`` into ``layout``, detaching it from any current layout.

    The hero builds the metadata widgets (AppID, snippets, SteamDB) first;
    the Info tab adopts them into the aside / title row. addWidget alone
    would leave the old layout holding the item.
    """
    parent = widget.parentWidget()
    if parent is not None and parent.layout() is not None:
        old = parent.layout()
        if old.indexOf(widget) >= 0:
            old.removeWidget(widget)
    if alignment:
        layout.addWidget(widget, stretch, alignment)
    else:
        layout.addWidget(widget, stretch)


def _style_header_button(btn, *, background, color, border="none", font_weight="600",
                         hover_background=None, hover_border=None, pressed_background=None,
                         focus_border=None, disabled_background=None, disabled_color=None,
                         disabled_border=None):
    """One shape for the title-row buttons: 36px high, min-width 150, 8px radius
    in every state. Callers keep only their fill (accent vs neutral)."""
    btn.setFixedHeight(36)
    btn.setMinimumWidth(150)
    hover = "border-radius: 8px;"
    if hover_background:
        hover += f" background-color: {hover_background};"
    if hover_border:
        hover += f" border-color: {hover_border};"
    pressed = ""
    if pressed_background:
        pressed = f"QPushButton:pressed {{ background-color: {pressed_background}; border-radius: 8px; }}"
    focus = ""
    if focus_border:
        focus = f"QPushButton:focus {{ border: 2px solid {focus_border}; border-radius: 8px; }}"
    disabled = "border-radius: 8px;"
    disabled += f" background-color: {disabled_background or background}; color: {disabled_color or color};"
    if disabled_border:
        disabled += f" border: {disabled_border};"
    btn.setStyleSheet(
        f"QPushButton {{ background-color: {background}; border: {border}; border-radius: 8px;"
        f" color: {color}; font-weight: {font_weight}; font-size: 9.5pt; }}"
        f"QPushButton:hover {{ {hover} }}"
        f"{pressed}{focus}"
        f"QPushButton:disabled {{ {disabled} }}"
    )
    return btn


_STUCK_FAILSAFE_MS = 20000


def _task_manager_processing(dialog, appid) -> bool:
    parent = getattr(dialog, "parent_window", None)
    owners = [parent, getattr(parent, "main_window", None) if parent else None]
    for owner in owners:
        tm = getattr(owner, "task_manager", None) if owner else None
        if tm is None:
            continue
        processing = getattr(tm, "is_processing", None)
        if processing is not None:
            try:
                if bool(processing() if callable(processing) else processing):
                    return True
            except Exception as e:
                logger.debug(f"[GameDetails] Could not read task_manager processing state: {e}")
            continue
        job = getattr(tm, "game_data", None)
        if isinstance(job, dict) and appid and str(job.get("appid")) == appid:
            return True
    return False


def _reset_stuck_header_buttons_if_idle(dialog) -> bool:
    """Failsafe for buttons left busy/disabled after a click that never started
    real work. Never touches a button while a fetch/job for this game runs."""
    appid = str(getattr(dialog, "appid", "") or "")
    parent = getattr(dialog, "parent_window", None)
    active = getattr(parent, "_active_fetches", None) if parent else None
    try:
        has_fetch = bool(active and (appid in active or getattr(dialog, "appid", None) in active))
    except Exception as e:
        logger.debug(f"[GameDetails] Could not read active fetches: {e}")
        has_fetch = False
    if has_fetch or _task_manager_processing(dialog, appid):
        return False
    reset = False
    validate_btn = getattr(dialog, "validate_btn", None)
    if (getattr(dialog, "_validate_click_pending", False) and validate_btn is not None
            and getattr(validate_btn, "_is_loading", False)):
        logger.warning(f"Stuck-button failsafe: resetting validate button for AppID {appid} (no fetch/job started)")
        validate_btn.set_loading(False)
        dialog._validate_click_pending = False
        try:
            update_validate_button(dialog)
        except Exception as e:
            logger.debug(f"Could not refresh validate button after failsafe reset: {e}")
        reset = True
    check_btn = getattr(dialog, "check_updates_btn", None)
    if (getattr(dialog, "_check_click_pending", False) and check_btn is not None
            and not check_btn.isEnabled()):
        try:
            vapor = _is_vapor_mode(dialog)
        except Exception as e:
            logger.debug(f"[GameDetails] Could not read vapor state for failsafe: {e}")
            vapor = False
        if not vapor:
            logger.warning(f"Stuck-button failsafe: re-enabling Check for Updates for AppID {appid} (no fetch/job started)")
            check_btn.setEnabled(True)
            dialog._check_click_pending = False
            reset = True
    return reset


def _arm_stuck_header_failsafe(dialog):
    """Arm (or coalesce-restart) the one dialog-owned single-shot failsafe."""
    timer = getattr(dialog, "_stuck_header_failsafe_timer", None)
    if timer is None:
        try:
            timer = QTimer(dialog)
        except Exception:
            timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: _reset_stuck_header_buttons_if_idle(dialog))
        dialog._stuck_header_failsafe_timer = timer
    timer.start(_STUCK_FAILSAFE_MS)
    return timer


class _InfoResponsiveFilter(QObject):
    """Aside beside the main column when wide, stacked below it when compact."""

    COMPACT_WIDTH = 720

    def __init__(self, dialog, outer_layout, columns_layout, aside):
        super().__init__(dialog)
        self._dialog = dialog
        self._outer = outer_layout
        self._columns = columns_layout
        self._aside = aside
        self._compact = None

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize and obj is self._dialog:
            self._apply(obj.width())
        return False

    def apply_now(self):
        self._apply(self._dialog.width())

    def _apply(self, width):
        compact = width < self.COMPACT_WIDTH
        if compact == self._compact:
            return
        self._compact = compact
        if compact:
            if self._columns.indexOf(self._aside) >= 0:
                self._columns.removeWidget(self._aside)
            self._outer.addWidget(self._aside)
        else:
            if self._outer.indexOf(self._aside) >= 0:
                self._outer.removeWidget(self._aside)
            if self._columns.indexOf(self._aside) < 0:
                self._columns.addWidget(self._aside, 1, Qt.AlignmentFlag.AlignTop)


def _ensure_dialog_install_path(dialog) -> Optional[str]:
    """Resolve and cache ``dialog.game_data['install_path']`` on demand."""
    gd = getattr(dialog, "game_data", None)
    if not isinstance(gd, dict):
        return None
    p = gd.get("install_path")
    if p and os.path.isdir(str(p)):
        return str(p)
    try:
        from utils.game_modes import resolve_installed_game_location

        resolved = resolve_installed_game_location(getattr(dialog, "appid", ""), gd)
        if resolved and resolved.get("install_path") and os.path.isdir(str(resolved["install_path"])):
            for key, val in resolved.items():
                if val is not None and (key not in gd or not gd.get(key) or key in ("is_installed", "installed", "install_path", "library_path", "source")):
                    gd[key] = val
            return str(resolved["install_path"])
    except Exception as e:
        logger.debug(f"[InfoTab] Could not resolve install path for {getattr(dialog, 'appid', '')}: {e}")
    return str(p) if p else None


def _install_drive_label(dialog) -> str:
    """Which drive the game is on ("Primary", "SD Card", ...)."""
    _ensure_dialog_install_path(dialog)
    path = dialog.game_data.get("library_path") or dialog.game_data.get("install_path") or ""
    if not path:
        return "Not found"
    try:
        from ui.dialogs.depot_selection.storage_targets import drive_label

        return drive_label(str(path)) or "Open"
    except Exception:
        return "Open"


def _is_vapor_mode(dialog, status: Optional[str] = None) -> bool:
    """Consistently check if the game is in AT0-M / Vapor mode across all attributes and update status."""
    gd = getattr(dialog, "game_data", None) or {}
    if status is None:
        try:
            from utils.update_status_cache import get_game_update_status
            aid = str(getattr(dialog, "appid", "") or gd.get("appid", "")).strip()
            status = get_game_update_status(aid) if aid else None
        except Exception:
            status = gd.get("update_status")
    return bool(
        getattr(dialog, "is_atom", False)
        or gd.get("is_atom")
        or gd.get("is_vapor")
        or gd.get("is_plugin_game")
        or str(status or "").lower() in ("vapor", "at0m", "at0-m")
        or gd.get("source") in ("Vapor", "at0-m", "AT0-M")
    )


def _game_tier(dialog) -> str:
    """Resolve (and cache) the game's capability tier for this dialog.

    Details can be opened without any library row context (updates panel,
    terminal), so the tier must come from the record and the DLC-only setting.
    """
    tier = getattr(dialog, "_game_tier", None)
    if tier:
        return tier
    try:
        from utils.game_modes import resolve_game_tier

        tier = resolve_game_tier(getattr(dialog, "game_data", {}) or {})
    except Exception as e:
        logger.debug(f"[InfoTab] Tier resolution failed for {getattr(dialog, 'appid', '')}: {e}")
        tier = "catalog"
    dialog._game_tier = tier
    return tier


def _refresh_branch_visibility(dialog) -> None:
    """Show the branch selector only with >1 real choice; ownership always hides it.

    Called at creation (single placeholder item, so hidden until branches
    arrive) and after every branch load/refresh, so an async refresh that
    brings (or removes) choices shows/hides the whole selector accordingly.
    """
    combo = getattr(dialog, "branch_combo", None)
    if combo is None:
        return
    from utils.game_modes import TIER_MANAGED

    combo.setVisible(
        combo.count() > 1
        and _game_tier(dialog) == TIER_MANAGED
        and not _is_vapor_mode(dialog)
    )


def _can_verify_dlc_only(dialog) -> bool:
    """True when an ASSella-mode DLC-only game has selected depots to verify/update.

    AT0-M/native DLC-only games stay owned by Steam. ASSella DLC-only games
    with an existing install folder and selected depots expose Verify / Repair
    / Update scoped strictly to those DLC depots (never the base game).
    """
    from utils.game_modes import TIER_DLC_ONLY

    if _game_tier(dialog) != TIER_DLC_ONLY:
        return False
    if _is_vapor_mode(dialog):
        return False
    appid = str(getattr(dialog, "appid", "") or "").strip()
    if not appid or appid in ("0", "N/A", "unknown"):
        return False
    from ui.dialogs.game_details.hero_header import _dlc_injection_source

    if _dlc_injection_source(dialog) == "native":
        return False
    gd = getattr(dialog, "game_data", None) or {}
    install_path = _ensure_dialog_install_path(dialog)
    if not install_path or not os.path.isdir(install_path):
        return False
    for key in ("selected_depots", "selected_depots_list"):
        selected = gd.get(key)
        if isinstance(selected, (list, tuple, set, frozenset)) and len(selected) > 0:
            return True
    try:
        from utils.depot_selection_store import load_depot_selection

        if load_depot_selection(appid).selected:
            return True
    except Exception as e:
        logger.debug(f"[InfoTab] Could not load saved depot selection for {appid}: {e}")
    try:
        depot_file = get_base_path() / "depots" / f"{appid}.depot"
        if depot_file.is_file() and depot_file.read_text(encoding="utf-8", errors="ignore").strip():
            return True
    except OSError as e:
        logger.debug(f"[InfoTab] Could not read depot file for {appid}: {e}")
    return False


def _require_managed_tier(dialog, action_label: str) -> bool:
    """Refuse an ASSella-managed action on a Steam-owned install, with a reason."""
    from utils.game_modes import TIER_DLC_ONLY, TIER_MANAGED
    from ui.dialogs.themed_message_box import ThemedMessageBox

    tier = _game_tier(dialog)
    if tier == TIER_MANAGED:
        return True

    name = dialog.game_data.get("game_name") or f"App {dialog.appid}"
    if tier == TIER_DLC_ONLY:
        message = (
            f"'{name}' is in DLC-Only mode.\n\n"
            "Its base game stays managed by Steam, so ASSella cannot "
            f"{action_label} it.\n\n"
            "Use Manage DLCs on the library row to change its DLC depots."
        )
    else:
        message = (
            f"Steam manages '{name}'.\n\n"
            f"ASSella cannot {action_label} it. Use Download DLCs on the "
            "library row to configure its DLC depots."
        )
    ThemedMessageBox.information(dialog, "Not Available", message)
    return False


def _branch_bid(dialog, branch: str) -> str:
    """Build id recorded for ``branch`` in the loaded branches dict (or "")."""
    b_dict = getattr(dialog, "_branches_dict", {})
    if isinstance(b_dict, dict):
        b_info = b_dict.get(branch, {})
        if isinstance(b_info, dict):
            return str(b_info.get("buildid", ""))
    return ""


_PLATFORM_ORDER = ("windows", "linux", "macos", "android")
_PLATFORM_DISPLAY = {
    "windows": "Windows",
    "linux": "Linux",
    "macos": "macOS",
    "android": "Android",
}


def _installed_platforms(dialog) -> tuple:
    """Platforms of this game's installed depots, from depot data only.

    Each installed depot id is resolved against this game's own depot
    records (installed entry, then the game's depot catalog); the most
    specific (smallest) non-empty candidate per depot wins, so a shared
    Win/Linux depot contributes both. An unmarked/shared candidate
    (``ALL_PLATFORMS``) contributes nothing - alone or beside a specific
    one - rather than claiming every OS. The host OS is never consulted,
    so an unknown platform stays unknown.
    """
    try:
        from utils.depot_platforms import platforms_for_depot
    except Exception:
        return ()
    gd = getattr(dialog, "game_data", None) or {}
    installed = gd.get("installed_depots") if isinstance(gd.get("installed_depots"), dict) else {}
    catalog = gd.get("depots") if isinstance(gd.get("depots"), dict) else {}

    def _entry(source, depot_id):
        if not isinstance(source, dict):
            return None
        if depot_id in source:
            return source[depot_id]
        if depot_id.isdigit() and int(depot_id) in source:
            return source[int(depot_id)]
        return None

    ids = [str(k) for k in installed.keys()]
    if not ids:
        selected = gd.get("selected_depots")
        if isinstance(selected, (list, tuple, set, frozenset)):
            ids = [str(s) for s in selected if isinstance(s, (str, int))]
    found = set()
    for depot_id in ids:
        candidates = []
        for entry in (_entry(installed, depot_id), _entry(catalog, depot_id)):
            if not isinstance(entry, dict):
                continue
            try:
                plats = platforms_for_depot(entry) or ()
            except Exception:
                plats = ()
            names = {str(p).lower() for p in plats if isinstance(p, str)}
            names.intersection_update(_PLATFORM_ORDER)
            if names:
                candidates.append(names)
        # ALL_PLATFORMS == _PLATFORM_ORDER here: shared/unmarked never claims
        # a platform in the aside; smallest specific candidate wins (ties
        # keep installed-first order).
        specific = [c for c in candidates if c != set(_PLATFORM_ORDER)]
        if specific:
            found.update(min(specific, key=len))
    return tuple(p for p in _PLATFORM_ORDER if p in found)


def refresh_details_aside(dialog) -> None:
    """Fill the aside's Details rows (status/builds/branch/platform)."""
    status_lbl = getattr(dialog, "_install_status_lbl", None)
    if status_lbl is None:
        return
    gd = getattr(dialog, "game_data", None) or {}

    resolved = _ensure_dialog_install_path(dialog)
    is_installed = bool(resolved and os.path.isdir(str(resolved))) and gd.get("is_installed", True) is not False
    status = str(gd.get("update_status") or "")
    if _is_vapor_mode(dialog, status or None):
        status_text = "Managed by Steam"
    elif not is_installed:
        status_text = "Not installed"
    elif status == "update_available":
        status_text = "Update available"
    elif status == "checking":
        status_text = "Checking…"
    elif status == "up_to_date":
        status_text = "Up to date"
    else:
        status_text = "Installed"
    status_lbl.setText(status_text)
    status_lbl.setToolTip(str(resolved or gd.get("install_path") or ""))

    installed_bid = ""
    if getattr(dialog, "settings", None):
        installed_bid = read_installed_build(dialog.appid, settings=dialog.settings) or ""
    if not installed_bid:
        installed_bid = str(gd.get("buildid") or "")
    if installed_bid == "Unknown":
        installed_bid = ""
    if hasattr(dialog, "_installed_build_lbl"):
        dialog._installed_build_lbl.setText(installed_bid or "—")

    combo = getattr(dialog, "branch_combo", None)
    sel_branch = (combo.currentData() if combo is not None else None) or str(gd.get("selected_branch") or "")
    installed_branch = ""
    if getattr(dialog, "settings", None):
        installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "", type=str) or ""
    if not installed_branch:
        installed_branch = str(gd.get("installed_branch") or "public")
    if not sel_branch:
        sel_branch = installed_branch
    latest_bid = _branch_bid(dialog, sel_branch) or str(
        gd.get("latest_buildid") or gd.get("buildid") or ""
    )
    if latest_bid == "Unknown":
        latest_bid = ""
    if hasattr(dialog, "_latest_build_lbl"):
        latest_text = (f"{latest_bid} ({sel_branch})" if sel_branch != "public" else latest_bid) or "—"
        _size_est = gd.get("update_size_estimate")
        if status == "update_available" and _size_est:
            from utils.text_format import format_size

            latest_text += f" \u00b7 ~{format_size(_size_est)} patch"
        dialog._latest_build_lbl.setText(latest_text)
    if hasattr(dialog, "_installed_branch_lbl"):
        branch_text = installed_branch
        if sel_branch != installed_branch:
            branch_text += f" (selected: {sel_branch})"
        dialog._installed_branch_lbl.setText(branch_text)
        dialog._installed_branch_lbl.setToolTip(
            f"Installed branch: {installed_branch}\nSelected branch: {sel_branch}"
        )
    if hasattr(dialog, "_platform_lbl"):
        platforms = _installed_platforms(dialog)
        dialog._platform_lbl.setText(
            ", ".join(_PLATFORM_DISPLAY.get(p, p.title()) for p in platforms) or "Unknown"
        )
        dialog._platform_lbl.setToolTip("Platforms of this game's installed depots")


def _append_duplicate_install_banner(dialog, lay) -> None:
    """Warn that this dialog is showing a folder Steam does not track.

    Two folders can claim one AppID (a renamed install next to its copy).
    Both appear in the library, but only one is launched, updated and
    uninstalled by Steam, and every action taken from this dialog follows the
    tracked one. Saying so here, with both paths, is the difference between a
    user deleting a stale copy and deleting the install they are playing.
    """
    if dialog.game_data.get(TRACKED_INSTALL_KEY) is not False:
        return

    install_path = str(dialog.game_data.get("install_path") or "")
    tracked_installdir = dialog.game_data.get(ACF_INSTALL_DIR_KEY)
    library_path = str(dialog.game_data.get("library_path") or "")
    tracked_path = ""
    if tracked_installdir and library_path:
        tracked_path = os.path.join(
            library_path, "steamapps", "common", str(tracked_installdir)
        )

    banner = QFrame()
    banner.setObjectName("duplicateInstallBanner")
    banner.setStyleSheet(
        "#duplicateInstallBanner {"
        " background-color: rgba(255, 183, 77, 0.10);"
        " border: 1px solid rgba(255, 183, 77, 0.35);"
        " border-radius: 8px;"
        " }"
        "#duplicateInstallBanner QLabel {"
        " background: transparent;"
        " border: none;"
        " }"
    )
    from utils.color_utils import surface_overlay_rgb as _ov_rgb

    _ov = _ov_rgb(str(getattr(dialog, "background_color", "#111318")))
    banner_layout = QVBoxLayout(banner)
    banner_layout.setContentsMargins(12, 10, 12, 10)
    banner_layout.setSpacing(4)

    title = QLabel("Duplicate install of this game")
    title.setStyleSheet("color: #FFB74D; font-size: 11pt; font-weight: bold;")
    banner_layout.addWidget(title)

    body = QLabel(describe_untracked_install(install_path, tracked_installdir))
    body.setWordWrap(True)
    body.setStyleSheet(f"color: rgba({_ov},0.75); font-size: 9pt;")
    banner_layout.addWidget(body)

    if install_path:
        this_path = QLabel(
            f"<span style='color:rgba({_ov},0.45)'>This folder:</span> "
            f"{html.escape(install_path)}"
        )
        this_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        this_path.setWordWrap(True)
        this_path.setStyleSheet(f"color: rgba({_ov},0.85); font-size: 9pt;")
        banner_layout.addWidget(this_path)

    if tracked_path:
        tracked_lbl = QLabel(
            f"<span style='color:rgba({_ov},0.45)'>Steam's folder:</span> "
            f"{html.escape(tracked_path)}"
        )
        tracked_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        tracked_lbl.setWordWrap(True)
        tracked_lbl.setStyleSheet(f"color: rgba({_ov},0.85); font-size: 9pt;")
        banner_layout.addWidget(tracked_lbl)

    lay.addWidget(banner)
    lay.addSpacing(14)


def _build_uninstall_tile(dialog, is_vapor_mode: bool) -> MaterialTile:
    """Uninstall tile: opens the unified uninstallation modal."""
    tile = MaterialTile("Uninstall", "Standard", dialog, is_toggle=False)
    tile.update_state(False, dialog.accent_color, inactive_sub="Standard")
    tile.title_lbl.setStyleSheet("font-weight: bold; font-size: 8.5pt; color: #E57373; background: transparent;")

    from utils.game_modes import TIER_DLC_ONLY, TIER_MANAGED

    tier = _game_tier(dialog)
    if tier != TIER_MANAGED:
        tile.setEnabled(False)
        tile.setToolTip(
            "DLC-Only games are uninstalled through the library's DLC actions."
            if tier == TIER_DLC_ONLY
            else "ASSella cannot uninstall a Steam-managed installation."
        )
        return tile

    tile.setToolTip("Uninstall game files and configure cleanup options.")
    tile.clicked.connect(lambda: do_standard_uninstall(dialog))
    return tile


def init_info_tab(dialog) -> None:
    """Info tab: main column (toggle rows + Online grouped rows) beside a rounded
    metadata/action aside; wide screens side-by-side, compact stacked."""
    inner = QWidget()
    inner.setStyleSheet("background: transparent;")
    lay = QVBoxLayout(inner)
    lay.setContentsMargins(20, 16, 20, 16)
    lay.setSpacing(0)

    _append_duplicate_install_banner(dialog, lay)

    scroll = QScrollArea()
    scroll.setWidget(inner)
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    dialog.uninstall_scroll = scroll

    # ── Columns: main (Updates/Online rows) + aside (metadata/actions) ───
    columns_widget = QWidget()
    columns_widget.setStyleSheet("background: transparent;")
    columns_layout = QHBoxLayout(columns_widget)
    columns_layout.setContentsMargins(0, 0, 0, 0)
    columns_layout.setSpacing(24)
    dialog._info_columns_layout = columns_layout

    main_wrap = QWidget()
    main_wrap.setStyleSheet("background: transparent;")
    main_layout = QVBoxLayout(main_wrap)
    main_layout.setContentsMargins(0, 0, 0, 0)
    main_layout.setSpacing(8)
    # Top-packed at its natural height: the aside drives the scroll height,
    # the main column must not stretch to match it (huge gaps between rows).
    columns_layout.addWidget(main_wrap, 3, Qt.AlignmentFlag.AlignTop)

    aside = QFrame()
    aside.setObjectName("gameDetailsAside")
    aside.setMinimumWidth(230)
    dialog._info_aside = aside
    aside_layout = QVBoxLayout(aside)
    aside_layout.setContentsMargins(18, 16, 18, 16)
    aside_layout.setSpacing(8)
    columns_layout.addWidget(aside, 1, Qt.AlignmentFlag.AlignTop)
    dialog._info_aside_layout = aside_layout
    dialog._info_aside_owns_chrome = True

    from utils.color_utils import get_raised_surface_tokens as _aside_tokens

    _at = _aside_tokens(getattr(dialog, "background_color", "#111318"))

    def _dl_row(key, value_widget):
        row = QWidget()
        row.setStyleSheet("background: transparent;")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 6, 0, 6)
        row_layout.setSpacing(12)
        key_lbl = QLabel(key)
        key_lbl.setObjectName("asideMetaKey")
        row_layout.addWidget(key_lbl, 0, Qt.AlignmentFlag.AlignLeft)
        row_layout.addStretch(1)
        _adopt(row_layout, value_widget, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        aside_layout.addWidget(row)
        return row

    # Existing hero widgets become the aside's metadata rows (no new data).
    if hasattr(dialog, "appid_lbl"):
        if isinstance(dialog.appid_lbl, QPushButton):
            dialog.appid_lbl.setStyleSheet(
                "QPushButton { background: transparent; border: none; padding: 0; text-align: right;"
                f" color: {_at['ink']}; font-size: 9.5pt; font-weight: 600; }}"
                f"QPushButton:hover {{ color: {dialog.accent_color}; text-decoration: underline; }}"
            )
        _dl_row("App ID", dialog.appid_lbl)
    if hasattr(dialog, "size_val_lbl"):
        _dl_row("Size", dialog.size_val_lbl)
    if hasattr(dialog, "build_val_lbl"):
        _dl_row("Build", dialog.build_val_lbl)
    if hasattr(dialog, "date_val_lbl"):
        _date_row = _dl_row("Date", dialog.date_val_lbl)
        if dialog.date_val_lbl.isHidden():
            _date_row.setVisible(False)
    from utils.game_modes import TIER_DLC_ONLY as _TIER_DLC_ONLY, TIER_MANAGED as _TIER_MANAGED
    from ui.dialogs.game_details.hero_header import _dlc_injection_source

    _tier_now = _game_tier(dialog)
    _dlc_src_now = _dlc_injection_source(dialog) if _tier_now == _TIER_DLC_ONLY else ""
    if _tier_now == _TIER_DLC_ONLY and _dlc_src_now == "native":
        _mode_label, _mode_tip = "<b>AT0-M</b>", "The base game and DLC depots are managed by Steam (AT0-M)."
    elif _tier_now == _TIER_DLC_ONLY:
        _mode_label, _mode_tip = "<b>ASSella</b>", "The base game belongs to Steam; ASSella manages DLC depots only."
    elif _is_vapor_mode(dialog):
        _mode_label, _mode_tip = "<b>AT0-M</b>", "Steam handles updates for AT0-M games."
    elif _tier_now == _TIER_MANAGED:
        _mode_label, _mode_tip = "<b>ASSella</b>", "Updates come from ASSella."
    else:
        _mode_label, _mode_tip = "Steam", "Steam manages this installation."
    _mode_text = QLabel(_mode_label)
    dialog._managed_by_lbl = _mode_text
    _mode_text.setStyleSheet(f"color: {_at['ink']}; font-size: 9.5pt; font-weight: 600; background: transparent;")
    _mode_text.setToolTip(_mode_tip)
    _mode_value = QWidget()
    _mode_value.setStyleSheet("background: transparent;")
    _mode_value_layout = QHBoxLayout(_mode_value)
    _mode_value_layout.setContentsMargins(0, 0, 0, 0)
    _mode_value_layout.setSpacing(6)
    if hasattr(dialog, "mode_logo_lbl"):
        _adopt(_mode_value_layout, dialog.mode_logo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
    _mode_value_layout.addWidget(_mode_text, 0, Qt.AlignmentFlag.AlignVCenter)
    if _tier_now == _TIER_DLC_ONLY:
        _dlc_badge = QLabel("DLC")
        _dlc_badge.setToolTip(_mode_tip)
        _dlc_badge.setStyleSheet(
            f"background: {_at['tint']}; color: {_at['ink']};"
            f" border: 1px solid {_at['border']}; border-radius: 6px;"
            " padding: 1px 6px; font-size: 7.5pt; font-weight: 700;"
        )
        dialog._managed_by_dlc_badge = _dlc_badge
        _mode_value_layout.addWidget(_dlc_badge, 0, Qt.AlignmentFlag.AlignVCenter)
    _dl_row("Managed by", _mode_value)

    # Explicit status check (existing check path, tier gating unchanged:
    # disabled for AT0-M, where Steam checks updates itself). It sits in the
    # title row immediately left of Verify (added below, once the title
    # actions layout exists), sized to match it: 36px high, same min-width.
    dialog.check_updates_btn = QPushButton("Check for Updates", dialog)
    dialog.check_updates_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.check_updates_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    _style_header_button(
        dialog.check_updates_btn,
        background=_at["tint"], color=_at["ink"], border=f"1px solid {_at['border']}",
        hover_background=_at["tint_hover"], hover_border=_at["border_hover"],
        disabled_background=_at["tint_disabled"], disabled_color=_at["ink_disabled"],
    )
    dialog.check_updates_btn.setToolTip("Check Steam for updates")
    dialog.check_updates_btn.clicked.connect(lambda: on_status_btn_clicked(dialog))
    if _is_vapor_mode(dialog):
        dialog.check_updates_btn.setEnabled(False)
        dialog.check_updates_btn.setToolTip("AT0-M games are updated natively by the Steam client.")

    def _detail_value_lbl(attr):
        lbl = QLabel("—")
        lbl.setStyleSheet(f"color: {_at['ink']}; font-size: 9.5pt; font-weight: 600; background: transparent;")
        setattr(dialog, attr, lbl)
        return lbl

    _dl_row("Status", _detail_value_lbl("_install_status_lbl"))
    _dl_row("Installed build", _detail_value_lbl("_installed_build_lbl"))
    _dl_row("Latest build", _detail_value_lbl("_latest_build_lbl"))
    _dl_row("Branch", _detail_value_lbl("_installed_branch_lbl"))
    _dl_row("Platform", _detail_value_lbl("_platform_lbl"))
    aside_layout.addSpacing(10)

    # Title-row action (Verify, hero right side); legacy hero falls back to a
    # row at the top of the main column. Open folder lives in the aside.
    _title_actions = getattr(dialog, "_title_actions_layout", None)
    _fallback_actions = QHBoxLayout() if _title_actions is None else None
    if _fallback_actions is not None:
        _fallback_actions.setContentsMargins(0, 0, 0, 0)
        _fallback_actions.setSpacing(8)
        main_layout.addLayout(_fallback_actions)

    def _add_title_action(widget, insert_first=False):
        target = _title_actions if _title_actions is not None else _fallback_actions
        _adopt(target, widget, 0, Qt.AlignmentFlag.AlignVCenter)
        if insert_first and _title_actions is not None:
            target.removeWidget(widget)
            target.insertWidget(0, widget, 0, Qt.AlignmentFlag.AlignVCenter)

    lay.addWidget(columns_widget)

    installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "", type=str) if dialog.settings else ""
    if not installed_branch:
        installed_branch = dialog.game_data.get("installed_branch", "public")
    acf_bid = str(dialog.game_data.get("buildid") or "").strip()
    installed_bid = acf_bid
    if dialog.settings:
        installed_bid = read_installed_build(
            dialog.appid, branch=installed_branch, settings=dialog.settings
        ) or acf_bid
    if acf_bid and acf_bid != "Unknown" and acf_bid != installed_bid:
        installed_bid = acf_bid
        if dialog.settings:
            stamp_installed_build(
                dialog.appid, acf_bid, branch=installed_branch, settings=dialog.settings
            )

    saved_b = dialog.settings.value(f"selected_branch/{dialog.appid}", "", type=str) if dialog.settings else ""
    if not saved_b or (installed_branch and installed_branch != "public" and saved_b == "public"):
        saved_b = installed_branch or "public"
    if dialog.settings:
        dialog.settings.setValue(f"selected_branch/{dialog.appid}", saved_b)

    is_vapor_mode = _is_vapor_mode(dialog)
    from utils.game_modes import TIER_DLC_ONLY, TIER_MANAGED

    tier = _game_tier(dialog)
    is_steam_owned = tier != TIER_MANAGED

    if is_vapor_mode:
        saved_b = "public"
        installed_branch = "public"
        if dialog.settings:
            dialog.settings.setValue(f"selected_branch/{dialog.appid}", "public")
            dialog.settings.setValue(f"installed_branch/{dialog.appid}", "public")
        dialog.game_data["installed_branch"] = "public"
        dialog.game_data["selected_branch"] = "public"

    dialog.branch_combo = CenteredComboBox()
    dialog.branch_combo.addItem(f"{saved_b} ({installed_bid})" if (installed_bid and not is_vapor_mode) else saved_b, saved_b)
    # Aside action column (branch → SteamDB → move → uninstall) shares one
    # actual height and width; every member is Expanding/Fixed at 36px.
    dialog.branch_combo.setFixedHeight(36)
    dialog.branch_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.branch_combo.setMinimumWidth(0)
    dialog.branch_combo.setMaxVisibleItems(5)
    if is_vapor_mode or is_steam_owned:
        dialog.branch_combo.setEnabled(False)
        dialog.branch_combo.setToolTip(
            "Branch selection is disabled for AT0-M games."
            if is_vapor_mode
            else "Branch selection is disabled: Steam manages this installation."
        )
    aside_layout.addWidget(dialog.branch_combo)
    _refresh_branch_visibility(dialog)  # one placeholder item yet: hidden

    # The existing SteamDB badge becomes the aside's full-width button.
    _steamdb_btn = getattr(dialog, "_steamdb_btn", None)
    if _steamdb_btn is not None:
        _steamdb_btn.setMinimumSize(0, 36)
        _steamdb_btn.setMaximumSize(16777215, 16777215)
        _steamdb_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        _steamdb_btn.setFixedHeight(36)
        _steamdb_btn.setIcon(QIcon())
        _steamdb_btn.setText("SteamDB")
        _adopt(aside_layout, _steamdb_btn)

    dialog.validate_btn = ProgressButton(
        validate_operation_label(
            ValidateOperation.VERIFY_BUILD if is_vapor_mode else ValidateOperation.VERIFY_REPAIR
        ),
        dialog,
    )
    dialog._validate_operation = (
        ValidateOperation.VERIFY_BUILD if is_vapor_mode else ValidateOperation.VERIFY_REPAIR
    )
    can_verify_dlc = _can_verify_dlc_only(dialog)
    if (is_vapor_mode or is_steam_owned) and not can_verify_dlc:
        dialog.validate_btn.setEnabled(False)
        if tier == TIER_DLC_ONLY:
            dialog.validate_btn.setToolTip("DLC-Only mode: the base game stays managed by Steam.")
        elif is_vapor_mode:
            dialog.validate_btn.setToolTip("Build verification is not available for AT0-M games.")
        else:
            dialog.validate_btn.setToolTip("Steam manages this installation; ASSella cannot install or verify it.")
        _style_header_button(
            dialog.validate_btn,
            background="rgba(255, 255, 255, 0.04)", color="rgba(255, 255, 255, 0.3)",
            border="1px solid rgba(255, 255, 255, 0.08)", font_weight="bold",
            disabled_background="rgba(255, 255, 255, 0.04)", disabled_color="rgba(255, 255, 255, 0.3)",
            disabled_border="1px solid rgba(255, 255, 255, 0.08)",
        )
    else:
        dialog.validate_btn.setEnabled(True)
        if can_verify_dlc:
            dialog.validate_btn.setToolTip(
                "Verify, repair, or update the selected DLC depots only (base game stays managed by Steam)."
            )
        _style_header_button(
            dialog.validate_btn,
            background="rgba(255, 255, 255, 0.047)", color="rgba(255, 255, 255, 0.294)",
            font_weight="bold",
        )
    _add_title_action(dialog.check_updates_btn)
    _add_title_action(dialog.validate_btn)

    _show_steam_managed_pill = (
        (is_vapor_mode or tier != TIER_MANAGED)
        and not can_verify_dlc
    )
    if _show_steam_managed_pill:
        dialog.check_updates_btn.setVisible(False)
        dialog.validate_btn.setVisible(False)
        _managed_pill = QLabel("Managed by Steam")
        _managed_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _managed_pill.setFixedHeight(36)
        _managed_pill.setToolTip(
            "Steam manages updates and file verification for this installation."
        )
        _managed_pill.setStyleSheet(
            f"background: {_at['tint']}; color: {_at['ink_muted']};"
            f" border: 1px solid {_at['border']}; border-radius: 8px;"
            " padding: 0 14px; font-size: 9pt; font-weight: 600;"
        )
        dialog._steam_managed_pill = _managed_pill
        _add_title_action(_managed_pill)

    if is_vapor_mode or is_steam_owned:
        # Steam owns branch, updates and verification for AT0-M, DLC-only and
        # unmanaged Steam installs alike (except ASSella DLC-only games with
        # selected depots, which expose scoped Verify/Update for those depots).
        dialog.branch_combo.setVisible(False)
        if not can_verify_dlc:
            dialog.validate_btn.setVisible(False)
        if tier == TIER_DLC_ONLY:
            note_text = (
                "DLC-Only mode: the base game stays managed by Steam. "
                "Verify / Update applies only to your selected DLC depots."
                if can_verify_dlc
                else "DLC-Only mode: the base game and its files belong to Steam. "
                "DLC depots are configured from the library's Manage DLCs action."
            )
        elif is_vapor_mode:
            note_text = "Steam client manages the properties of the game."
        else:
            note_text = (
                "Steam manages this installation. ASSella cannot install, verify or move it; "
                "use Download DLCs on the library row to configure its DLC depots."
            )
        note = QLabel(note_text)
        note.setWordWrap(True)
        note.setStyleSheet("color: rgba(255,255,255,0.6); font-size: 9pt; border: 1px dashed rgba(255,255,255,0.14);"
                           " border-radius: 8px; padding: 8px 12px; background: transparent;")
        main_layout.addWidget(note)
        main_layout.addSpacing(6)

    # ── Tiles: Open folder (aside, below branch) · toggle rows · Uninstall (aside) ───
    # The status and DLC-mode tiles still exist (their logic and settings are
    # unchanged) but are not shown: status lives in the hero status line,
    # DLC mode is chosen elsewhere now.
    hidden_tiles = QWidget()
    hidden_tiles.setVisible(False)
    hidden_layout = QHBoxLayout(hidden_tiles)
    main_layout.addWidget(hidden_tiles)

    dialog.status_tile = MaterialTile("STATUS UNKNOWN", "Click to check", dialog, is_toggle=False)
    dialog.status_tile.clicked.connect(lambda: on_status_btn_clicked(dialog))
    hidden_layout.addWidget(dialog.status_tile)

    dialog.folder_tile = MaterialTile("Open folder", "", dialog, is_toggle=False)
    dialog.folder_tile.update_state(False, dialog.accent_color, inactive_sub=_install_drive_label(dialog))

    def _open_game_folder():
        p = _ensure_dialog_install_path(dialog)
        if not p or not os.path.isdir(p):
            logger.info(f"[InfoTab] Game folder not found for AppID {dialog.appid}: {p!r}")
        if hasattr(dialog, "parent_window") and dialog.parent_window:
            dialog.parent_window._open_folder(p)

    dialog.folder_tile.clicked.connect(_open_game_folder)
    dialog.folder_tile.setFixedHeight(36)
    dialog.folder_tile.setMinimumWidth(0)
    dialog.folder_tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.folder_tile.sub_lbl.setVisible(False)
    # Full-width aside button directly below the branch selector (equal size
    # to the other aside actions); a direct aside child, so it stays visible
    # and accessible when the branch selector is hidden. Verify stays in the
    # title row above.
    _branch_idx = aside_layout.indexOf(dialog.branch_combo)
    if _branch_idx >= 0:
        aside_layout.insertWidget(_branch_idx + 1, dialog.folder_tile)
    else:
        aside_layout.addWidget(dialog.folder_tile)
    dialog.folder_tile.setToolTip(str(dialog.game_data.get("install_path") or ""))

    dialog.dlc_tile = MaterialTile("DLC Mode", "Inactive", dialog, is_toggle=True)
    is_dlc = dialog.settings.value(f"dlc_only_mode/{dialog.appid}", False, type=bool) if dialog.settings else False
    dialog.dlc_tile.update_state(is_dlc, dialog.accent_color)
    dialog.dlc_tile.clicked.connect(lambda: on_dlc_only_toggled(dialog, dialog.dlc_tile.isChecked()))
    hidden_layout.addWidget(dialog.dlc_tile)

    dialog.pin_tile = MaterialTile("Keep custom build", "Inactive", dialog, is_toggle=True, row_mode=True)
    if is_vapor_mode:
        # A pinned build is a ManifestIds entry in config.yaml; QSettings only
        # remembers builds pinned from the details dialog itself.
        from core.native_steam.steam_manifest_pinning import is_atom_game_pinned_in_config
        is_pinned = is_atom_game_pinned_in_config(dialog.appid, game_data=dialog.game_data)
    else:
        is_pinned = dialog.settings.value(f"pin_build/{dialog.appid}", False, type=bool) if dialog.settings else False
    dialog.pin_tile.update_state(is_pinned, dialog.accent_color)
    dialog.pin_tile.clicked.connect(lambda: on_pin_build_toggled(dialog, dialog.pin_tile.isChecked()))

    is_exclude = dialog.settings.value(f"exclude_from_update_all/{dialog.appid}", False, type=bool) if dialog.settings else False
    dialog.update_all_tile = MaterialTile("Include in bulk updates", "Include" if not is_exclude else "Exclude", dialog, is_toggle=True, row_mode=True)
    dialog.exclude_tile = dialog.update_all_tile
    dialog.update_all_tile.setChecked(not is_exclude)
    dialog.update_all_tile.update_state(not is_exclude, dialog.accent_color if not is_exclude else "#e05a47", active_sub="Include", inactive_sub="Exclude")

    if is_vapor_mode:
        dialog.update_all_tile.setChecked(False)
        dialog.update_all_tile.update_state(False, "#757575", active_sub="Include", inactive_sub="Exclude")
        dialog.update_all_tile.setEnabled(False)
        dialog.update_all_tile.setStyleSheet("""
            QPushButton, QPushButton:disabled {
                background-color: rgba(255, 255, 255, 0.02);
                border: 1px solid rgba(255, 255, 255, 0.05);
                border-radius: 8px;
            }
        """)
        dialog.update_all_tile.title_lbl.setStyleSheet("font-weight: bold; font-size: 8.5pt; color: rgba(255, 255, 255, 0.3); background: transparent;")
        dialog.update_all_tile.sub_lbl.setStyleSheet("font-size: 7.5pt; color: rgba(255, 255, 255, 0.2); background: transparent;")
        dialog.update_all_tile.setToolTip("AT0-M games are excluded from Update All.")
        if dialog.settings:
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", True)
    elif is_pinned:
        dialog.update_all_tile.setChecked(False)
        dialog.update_all_tile.update_state(False, "#e05a47", active_sub="Include", inactive_sub="Exclude")
        dialog.update_all_tile.setEnabled(False)
        if dialog.settings:
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", True)

    def _update_all_toggled(checked):
        is_exc = not checked
        dialog.update_all_tile.update_state(checked, dialog.accent_color if checked else "#e05a47", active_sub="Include", inactive_sub="Exclude")
        if dialog.settings:
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", is_exc)

    dialog.update_all_tile.clicked.connect(lambda: _update_all_toggled(dialog.update_all_tile.isChecked()))
    main_layout.addWidget(dialog.update_all_tile)
    main_layout.addWidget(dialog.pin_tile)

    dialog.uninstall_tile = _build_uninstall_tile(dialog, is_vapor_mode)
    dialog.uninstall_tile.setFixedHeight(36)
    dialog.uninstall_tile.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.uninstall_tile.setMinimumWidth(0)
    # Added to the aside after the Move buttons below (aside order).


    # ── Online: SLSonline · Id · Netsock · EOS Proxy · EOS Experimental ───
    # Grouped full-width rows: label + state text left, switch right.
    main_layout.addSpacing(8)
    online_lbl = QLabel("Online")
    online_lbl.setObjectName("infoSectionTitle")
    main_layout.addWidget(online_lbl)
    bottom_tiles_widget = QWidget()
    bottom_tiles_widget.setStyleSheet("background: transparent;")
    dialog.bottom_tiles_widget = bottom_tiles_widget
    online_col = QVBoxLayout(bottom_tiles_widget)
    online_col.setContentsMargins(0, 0, 0, 0)
    online_col.setSpacing(8)
    dialog.bottom_tiles_layout = online_col
    main_layout.addWidget(bottom_tiles_widget)

    def _online_row(tile):
        tile.setFixedHeight(52)
        tile.sub_lbl.setVisible(True)
        tile_layout = tile.layout()
        if tile_layout is not None and tile_layout.indexOf(tile.knob) == 0:
            tile_layout.removeWidget(tile.knob)
            tile_layout.addWidget(tile.knob, 0, Qt.AlignmentFlag.AlignVCenter)
        online_col.addWidget(tile)

    dialog.sls_container = QFrame()  # kept for older callers
    dialog.sls_tile = SwitchTile("SLSonline", "Inactive", dialog, is_toggle=True, row_mode=True)
    _online_row(dialog.sls_tile)

    dialog.sls_input_container = QFrame()
    dialog.sls_input_container.setFixedHeight(34)
    dialog.sls_input_container.setStyleSheet(
        "QFrame { background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.12); border-radius: 8px; }"
    )
    sls_input_lay = QHBoxLayout(dialog.sls_input_container)
    sls_input_lay.setContentsMargins(10, 0, 6, 0)
    sls_input_lay.setSpacing(6)
    fl = QLabel("Id:")
    fl.setStyleSheet("color: rgba(255,255,255,0.75); font-size: 8.5pt; font-weight: 600; border: none; background: transparent;")
    dialog.sls_input = QLineEdit()
    dialog.sls_input.setPlaceholderText("480")
    dialog.sls_input.setValidator(QIntValidator(0, 9999999))
    dialog.sls_input.setFixedSize(64, 24)
    dialog.sls_input.setToolTip("Fake AppID SLSonline uses for this game")
    dialog.sls_input.setStyleSheet(f"""
        QLineEdit {{ background: rgba(0,0,0,0.25); border: 1px solid rgba(255,255,255,0.15); border-radius: 8px;
            color: #FFFFFF; font-size: 9pt; font-weight: 600; padding: 0 6px; }}
        QLineEdit:focus {{ border-color: {dialog.accent_color}; }}
        QLineEdit:read-only {{ color: rgba(255,255,255,0.55); }}
    """)
    sls_input_lay.addWidget(fl)
    sls_input_lay.addWidget(dialog.sls_input)
    dialog.sls_input_container.setVisible(False)
    sls_input_lay.addStretch(1)
    online_col.addWidget(dialog.sls_input_container)

    dialog.netsock_tile = SwitchTile("Netsock", "Inactive", dialog, is_toggle=True, row_mode=True)
    dialog.netsock_tile.setVisible(False)
    _online_row(dialog.netsock_tile)

    dialog.eos_tile = SwitchTile("EOS Proxy", "Inactive", dialog, is_toggle=True, row_mode=True)
    dialog.eos_tile.setVisible(False)
    _online_row(dialog.eos_tile)

    dialog.eos_exp_tile = SwitchTile("EOS Experimental", "", dialog, is_toggle=False, row_mode=True)
    dialog.eos_exp_tile.setEnabled(False)
    dialog.eos_exp_tile.setToolTip("Experimental EOS proxy (coming later)")
    dialog.eos_exp_tile.setVisible(False)
    _online_row(dialog.eos_exp_tile)  # not offered yet; stays hidden

    dialog.bypass_tile = SwitchTile("Launcher Bypass", "Inactive", dialog, is_toggle=True, row_mode=True)
    dialog.bypass_tile.setVisible(False)
    _online_row(dialog.bypass_tile)
    for _t in (dialog.sls_tile, dialog.netsock_tile, dialog.eos_tile, dialog.eos_exp_tile, dialog.bypass_tile):
        _t.update_state(False, dialog.accent_color)
    # ── AT0-M Mode Transition Buttons (Move to AT0-M / Move to ASSella) ───
    # (The "Managed by" text lives in the aside's metadata rows above.)
    dialog.move_to_vapor_btn = QPushButton("Move to AT0-M")
    dialog.move_to_vapor_btn.setFixedHeight(36)
    dialog.move_to_vapor_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.move_to_vapor_btn.setMinimumWidth(0)
    dialog.move_to_vapor_btn.setCursor(Qt.CursorShape.PointingHandCursor if not is_vapor_mode else Qt.CursorShape.ArrowCursor)

    dialog.remove_from_vapor_btn = QPushButton("Move to ASSella")
    dialog.remove_from_vapor_btn.setFixedHeight(36)
    dialog.remove_from_vapor_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.remove_from_vapor_btn.setMinimumWidth(0)
    dialog.remove_from_vapor_btn.setCursor(Qt.CursorShape.PointingHandCursor if is_vapor_mode else Qt.CursorShape.ArrowCursor)

    accent_hex = dialog.accent_color or "#C06C84"
    # Hover ink readable on the accent tint in either polarity (was white:
    # invisible on a light surface's pale tint).
    from utils.color_utils import get_best_foreground_color as _best_fg

    accent_hover_ink = _best_fg(
        str(getattr(dialog, "background_color", "#111318")),
        dark_color="#121214",
        light_color="#FFFFFF",
    )
    try:
        qc = QColor(accent_hex)
        r, g, b, _ = qc.getRgb()
    except Exception:
        r, g, b = 192, 108, 132

    accent_trans_active_style = f"""
        QPushButton {{
            background-color: rgba({r}, {g}, {b}, 0.16);
            border: 1px solid rgba({r}, {g}, {b}, 0.45);
            border-radius: 8px;
            color: {accent_hex};
            font-weight: bold;
            font-size: 9.5pt;
            padding: 0 16px;
        }}
        QPushButton:hover {{
            background-color: rgba({r}, {g}, {b}, 0.28);
            border-color: {accent_hex};
            color: {accent_hover_ink};
        }}
        QPushButton:pressed {{
            background-color: rgba({r}, {g}, {b}, 0.38);
            color: {accent_hover_ink};
        }}
        QPushButton:focus {{
            border: 2px solid {accent_hex};
        }}
    """

    trans_disabled_style = """
        QPushButton, QPushButton:disabled {
            background-color: rgba(255, 255, 255, 0.025);
            border: 1px solid rgba(255, 255, 255, 0.06);
            border-radius: 8px;
            color: rgba(255, 255, 255, 0.25);
            font-weight: bold;
            font-size: 9.5pt;
            padding: 0 16px;
        }
    """

    from utils.game_modes import is_standalone_game
    if is_steam_owned:
        reason = (
            "This game is DLC-only: its base game belongs to Steam. Manage DLCs from the library."
            if tier == TIER_DLC_ONLY
            else "Steam manages this installation; ASSella cannot move it to AT0-M."
        )
        dialog.move_to_vapor_btn.setEnabled(False)
        dialog.move_to_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.move_to_vapor_btn.setToolTip(reason)

        dialog.remove_from_vapor_btn.setEnabled(False)
        dialog.remove_from_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.remove_from_vapor_btn.setToolTip(reason)
    elif is_standalone_game(dialog.game_data):
        dialog.move_to_vapor_btn.setEnabled(False)
        dialog.move_to_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.move_to_vapor_btn.setToolTip("Standalone custom folder games cannot be moved to AT0-M.")

        dialog.remove_from_vapor_btn.setEnabled(False)
        dialog.remove_from_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.remove_from_vapor_btn.setToolTip("Game is installed standalone in a custom folder.")
    elif is_vapor_mode:
        dialog.move_to_vapor_btn.setEnabled(False)
        dialog.move_to_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.move_to_vapor_btn.setToolTip("Game is already in AT0-M (Steam Native) mode.")

        dialog.remove_from_vapor_btn.setEnabled(True)
        dialog.remove_from_vapor_btn.setStyleSheet(accent_trans_active_style)
        dialog.remove_from_vapor_btn.setToolTip("Convert game back to ASSella managed.")
    else:
        dialog.move_to_vapor_btn.setEnabled(True)
        dialog.move_to_vapor_btn.setStyleSheet(accent_trans_active_style)
        dialog.move_to_vapor_btn.setToolTip("Convert game to plugin AT0-M (Steam Native) mode.")

        dialog.remove_from_vapor_btn.setEnabled(False)
        dialog.remove_from_vapor_btn.setStyleSheet(trans_disabled_style)
        dialog.remove_from_vapor_btn.setToolTip("Game is currently ASSella managed, not in plugin AT0-M.")

    dialog.move_to_vapor_btn.clicked.connect(lambda: on_move_to_vapor_clicked(dialog))
    dialog.remove_from_vapor_btn.clicked.connect(lambda: on_remove_from_vapor_clicked(dialog))

    dialog.move_to_vapor_btn.setVisible(not is_vapor_mode)
    dialog.remove_from_vapor_btn.setVisible(is_vapor_mode)
    aside_layout.addWidget(dialog.move_to_vapor_btn)
    aside_layout.addWidget(dialog.remove_from_vapor_btn)
    aside_layout.addWidget(dialog.uninstall_tile)
    aside_layout.addStretch(1)

    dialog._info_inner = inner
    dialog._info_responsive_filter = _InfoResponsiveFilter(dialog, lay, columns_layout, aside)
    dialog.installEventFilter(dialog._info_responsive_filter)
    dialog._info_responsive_filter.apply_now()

    dialog.validate_btn.clicked.connect(lambda: on_validate_btn_clicked(dialog))
    dialog.branch_combo.currentIndexChanged.connect(lambda: on_branch_combo_changed(dialog))

    load_branches_immediate(dialog)
    update_status_ui(dialog, dialog.game_data.get("update_status"))

    if dialog.parent_window and hasattr(dialog.parent_window, "game_manager") and dialog.parent_window.game_manager:
        dialog.parent_window.game_manager.game_update_status_changed.connect(dialog._on_status_changed)

        def _cleanup_signals():
            if dialog.parent_window and hasattr(dialog.parent_window, "game_manager") and dialog.parent_window.game_manager:
                try:
                    dialog.parent_window.game_manager.game_update_status_changed.disconnect(dialog._on_status_changed)
                except Exception as e:
                    logger.debug(f"[GameDetails] Could not disconnect game_update_status_changed: {e}")
        dialog.finished.connect(_cleanup_signals)

    info_tab_container = QWidget()
    info_tab_container.setStyleSheet("background: transparent;")
    info_tab_layout = QVBoxLayout(info_tab_container)
    info_tab_layout.setContentsMargins(0, 0, 0, 0)
    info_tab_layout.setSpacing(0)
    info_tab_layout.addWidget(scroll, 1)

    dialog.stacked.addWidget(info_tab_container)


def load_branches_immediate(dialog) -> None:
    """Load branches synchronously from DB cache for instant startup display."""
    appid = dialog.appid
    loaded_from_cache = False

    try:
        from managers.db_manager import DatabaseManager
        db = DatabaseManager()
        app_info = db.get_app_info(appid, bypass_expiration=True)
        cached_branches = app_info.get("branches") if app_info else None
        if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
            on_branches_loaded(dialog, cached_branches)
            loaded_from_cache = True
        elif app_info and app_info.get("buildid"):
            fallback = {"public": {"buildid": str(app_info.get("buildid"))}}
            on_branches_loaded(dialog, fallback)
        elif dialog.game_data.get("buildid"):
            fallback = {"public": {"buildid": str(dialog.game_data.get("buildid"))}}
            on_branches_loaded(dialog, fallback)
    except Exception as e:
        logger.debug(f"[GameDetails] Could not load the branch list: {e}")

    if loaded_from_cache:
        threading.Thread(target=lambda: silent_refresh_branches(dialog), daemon=True).start()
    else:
        dialog._is_fetching_branches = True
        if hasattr(dialog, "validate_btn"):
            dialog.validate_btn.setEnabled(False)
            dialog.validate_btn.setText("Fetching...")
            dialog.validate_btn.setToolTip("Fetching branch and depot data from Steam...")
        load_branches_async(dialog, force_refresh=True)


def load_branches_async(dialog, force_refresh: bool = False) -> None:
    appid = dialog.appid

    if not force_refresh:
        try:
            from managers.db_manager import DatabaseManager
            db = DatabaseManager()
            app_info = db.get_app_info(appid, bypass_expiration=True)
            cached_branches = app_info.get("branches") if app_info else None
            if cached_branches and isinstance(cached_branches, dict) and len(cached_branches) > 0:
                if not sip.isdeleted(dialog):
                    dialog.branches_loaded.emit(cached_branches)
                threading.Thread(target=lambda: silent_refresh_branches(dialog), daemon=True).start()
                return
            elif app_info and app_info.get("buildid"):
                fallback = {"public": {"buildid": str(app_info.get("buildid"))}}
                if not sip.isdeleted(dialog):
                    dialog.branches_loaded.emit(fallback)
                threading.Thread(target=lambda: silent_refresh_branches(dialog), daemon=True).start()
                return
        except Exception as e:
            logger.debug(f"[GameDetails] Could not read the cached build id: {e}")

    def _fetch():
        try:
            from core.steam_api import get_app_branches
            return get_app_branches(appid, force_refresh=True)
        except BaseException as e:
            logger.error(f"Error fetching branches for {appid}: {e}")
            return {"public": {"buildid": ""}}

    def run_thread():
        b_data = _fetch()
        if not sip.isdeleted(dialog):
            dialog.branches_loaded.emit(b_data)

    threading.Thread(target=run_thread, daemon=True).start()


def silent_refresh_branches(dialog) -> None:
    try:
        from core.steam_api import get_app_branches
        fresh = get_app_branches(dialog.appid, force_refresh=True)
        if fresh and not sip.isdeleted(dialog):
            dialog.branches_loaded.emit(fresh)
    except BaseException as e:
        logger.debug(f"[GameDetails] Background branch refresh failed: {e}")


def on_branches_loaded(dialog, branches_dict: dict) -> None:
    dialog._is_fetching_branches = False
    try:
        if not branches_dict or not isinstance(branches_dict, dict):
            branches_dict = {"public": {"buildid": str(dialog.game_data.get("buildid") or "")}}
        branches_dict = dict(branches_dict)
        dialog._branches_dict = branches_dict
        dialog.branch_combo.blockSignals(True)
        dialog.branch_combo.clear()

        is_vm = _is_vapor_mode(dialog)

        sorted_keys = sorted(branches_dict.keys(), key=lambda k: (0 if k == "public" else 1, k))
        if is_vm:
            installed_branch = "public"
            saved_branch = "public"
            if dialog.settings:
                dialog.settings.setValue(f"selected_branch/{dialog.appid}", "public")
                dialog.settings.setValue(f"installed_branch/{dialog.appid}", "public")
            dialog.game_data["installed_branch"] = "public"
            dialog.game_data["selected_branch"] = "public"
        else:
            installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "", type=str) if dialog.settings else ""
            if not installed_branch:
                installed_branch = dialog.game_data.get("installed_branch", "public")
            saved_branch = dialog.settings.value(f"selected_branch/{dialog.appid}", "", type=str) if dialog.settings else ""
            if not saved_branch or (installed_branch and installed_branch != "public" and saved_branch == "public"):
                saved_branch = installed_branch or "public"

            if saved_branch and saved_branch not in branches_dict:
                installed_bid = read_installed_build(
                    dialog.appid, branch=saved_branch, settings=dialog.settings
                ) if dialog.settings else ""
                branches_dict[saved_branch] = {"buildid": installed_bid or ""}
                sorted_keys.append(saved_branch)
                logger.info(
                    f"Branch '{saved_branch}' for {dialog.appid} not in fetched branch list "
                    f"({list(branches_dict.keys())}); keeping user's selection."
                )

        select_idx = 0
        for idx, b_name in enumerate(sorted_keys):
            b_info = branches_dict[b_name]
            bid = str(b_info.get("buildid", "")) if isinstance(b_info, dict) else ""
            label = f"{b_name} ({bid})" if (bid and not is_vm) else b_name
            dialog.branch_combo.addItem(label, b_name)
            if b_name == ("public" if is_vm else saved_branch):
                select_idx = idx

        dialog.branch_combo.setCurrentIndex(select_idx)
        if is_vm:
            dialog.branch_combo.setEnabled(False)
            dialog.branch_combo.setToolTip("Branch selection is disabled for AT0-M games.")
    except Exception as e:
        logger.error(f"Error in _on_branches_loaded: {e}", exc_info=True)
        dialog.branch_combo.clear()
        fallback_branch = dialog.settings.value(f"selected_branch/{dialog.appid}", "", type=str) if dialog.settings else "public"
        installed_bid = (read_installed_build(dialog.appid, settings=dialog.settings) or str(dialog.game_data.get("buildid") or "")) if dialog.settings else ""
        dialog.branch_combo.addItem(f"{fallback_branch} ({installed_bid})" if installed_bid else fallback_branch, fallback_branch)
    finally:
        dialog.branch_combo.blockSignals(False)
        _refresh_branch_visibility(dialog)
        try:
            on_branch_combo_changed(dialog)
        except Exception as e:
            logger.error(f"Error in on_branch_combo_changed: {e}", exc_info=True)


def on_branch_combo_changed(dialog) -> None:
    is_vm = _is_vapor_mode(dialog)
    if is_vm:
        sel_branch = "public"
        if dialog.settings:
            dialog.settings.setValue(f"selected_branch/{dialog.appid}", "public")
            dialog.settings.setValue(f"installed_branch/{dialog.appid}", "public")
        dialog.game_data["installed_branch"] = "public"
        dialog.game_data["selected_branch"] = "public"
    else:
        sel_branch = dialog.branch_combo.currentData() or "public"
        if dialog.settings:
            dialog.settings.setValue(f"selected_branch/{dialog.appid}", sel_branch)

    b_dict = getattr(dialog, "_branches_dict", {})
    b_info = b_dict.get(sel_branch, {}) if isinstance(b_dict, dict) else {}
    branch_bid = str(b_info.get("buildid", "")) if isinstance(b_info, dict) else ""

    installed_bid = dialog._get_installed_buildid()
    installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "public", type=str) if dialog.settings else "public"
    if installed_bid and installed_branch == sel_branch and dialog.settings:
        stamp_installed_build(dialog.appid, installed_bid, branch=sel_branch, settings=dialog.settings)

    # Format human-readable date if branch timebuildupdated/timeupdated is present
    branch_date_str = ""
    if isinstance(b_info, dict):
        raw_ts = b_info.get("timebuildupdated") or b_info.get("timeupdated")
        if raw_ts:
            try:
                ts_int = int(raw_ts)
                if ts_int > 1000000000:
                    from datetime import datetime
                    branch_date_str = datetime.fromtimestamp(ts_int).strftime("%b %d, %Y")
            except (ValueError, TypeError, OverflowError):
                branch_date_str = ""

    if hasattr(dialog, "build_val_lbl"):
        from ui.dialogs.game_details.hero_header import set_build_snippet

        date_part = f" ({branch_date_str})" if branch_date_str else ""
        if installed_bid:
            is_older = False
            if branch_bid and sel_branch == installed_branch:
                try:
                    is_older = int(installed_bid) < int(branch_bid)
                except (ValueError, TypeError):
                    is_older = (branch_bid != installed_bid)
            if is_older:
                set_build_snippet(dialog, installed_bid, "update",
                                  f"Installed build {installed_bid}\nLatest on Steam ({sel_branch}): {branch_bid}{date_part}")
            elif sel_branch != installed_branch:
                # A different branch is selected, so the installed public build
                # cannot be called "up to date"; installing this branch swaps
                # the files.
                set_build_snippet(dialog, installed_bid, "unknown",
                                  f"Installed build {installed_bid} on {installed_branch}\n"
                                  f"Selected branch {sel_branch}: {branch_bid or 'unknown build'}{date_part}")
            else:
                set_build_snippet(dialog, installed_bid, "ok", f"Installed build {installed_bid}{date_part} - up to date")
        elif branch_bid:
            set_build_snippet(dialog, "", "unknown", f"Latest on Steam ({sel_branch}): {branch_bid}{date_part}")
        else:
            set_build_snippet(dialog, "", "unknown")

    refresh_details_aside(dialog)
    update_validate_button(dialog)


def update_validate_button(dialog) -> None:
    if not hasattr(dialog, "validate_btn") or not dialog.validate_btn:
        return

    from utils.game_modes import TIER_MANAGED

    can_verify_dlc = _can_verify_dlc_only(dialog)
    if _game_tier(dialog) != TIER_MANAGED and not can_verify_dlc:
        dialog._validate_operation = ValidateOperation.NONE
        dialog.validate_btn.setEnabled(False)
        return

    is_vm = _is_vapor_mode(dialog)
    if is_vm:
        dialog._validate_operation = ValidateOperation.VERIFY_BUILD
        dialog.validate_btn.setEnabled(False)
        dialog.validate_btn.setText(validate_operation_label(ValidateOperation.VERIFY_BUILD))
        dialog.validate_btn.setToolTip("Build verification is not available for AT0-M games.")
        _style_header_button(
            dialog.validate_btn,
            background="rgba(255, 255, 255, 0.04)", color="rgba(255, 255, 255, 0.3)",
            border="1px solid rgba(255, 255, 255, 0.08)", font_weight="bold",
            disabled_background="rgba(255, 255, 255, 0.04)", disabled_color="rgba(255, 255, 255, 0.3)",
            disabled_border="1px solid rgba(255, 255, 255, 0.08)",
        )
        return

    if getattr(dialog, "_is_fetching_branches", False):
        dialog._validate_operation = ValidateOperation.FETCHING
        dialog.validate_btn.setEnabled(False)
        dialog.validate_btn.setText(validate_operation_label(ValidateOperation.FETCHING))
        dialog.validate_btn.setToolTip("Fetching branch and depot data from Steam...")
        return

    # A fetch/update is already running or just started. Recomputing the label
    # here used to clear the spinner (set_progress(0.0) / setEnabled(True)) and
    # made the button look dead until the job actually started.
    if getattr(dialog.validate_btn, "_is_loading", False):
        return
    parent_window = getattr(dialog, "parent_window", None)
    active_fetches = getattr(parent_window, "_active_fetches", None) if parent_window else None
    if active_fetches and str(dialog.appid) in active_fetches:
        return

    sel_branch = dialog.branch_combo.currentData() or "public" if hasattr(dialog, "branch_combo") else "public"
    installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "public", type=str) if dialog.settings else "public"
    pinned = dialog.settings.value(f"pin_build/{dialog.appid}", False, type=bool) if dialog.settings else False
    if pinned:
        reconstruct_manifests_from_depotcache(dialog)
    installed_bid = read_installed_build(dialog.appid, settings=dialog.settings) if dialog.settings else ""

    manifests_dir = get_base_path() / "hubcap_manifests"
    specific_zip = manifests_dir / f"accela_fetch_{dialog.appid}_build_{installed_bid}.zip" if installed_bid else None

    if pinned and specific_zip and specific_zip.exists():
        has_cache = True
    elif sel_branch != "public":
        local_zip = manifests_dir / f"accela_fetch_{dialog.appid}_branch_{sel_branch}.zip"
        has_cache = local_zip.exists()
    else:
        local_zip = manifests_dir / f"accela_fetch_{dialog.appid}.zip"
        has_cache = local_zip.exists()

    same_branch = (installed_branch == sel_branch)

    from managers.depot_key_manager import DepotKeyManager
    dkm = DepotKeyManager()
    has_keys = dkm.has_depot_keys(dialog.appid)
    is_missing_manifest_or_lua = (not has_cache) or (not has_keys)

    dialog.validate_btn.setEnabled(True)

    accent_hex = dialog.accent_color or "#C06C84"
    try:
        from utils.color_utils import get_semantic_colors
        sem = get_semantic_colors(accent_hex)
        success_hex = sem.get("success", "#a8dab5")
    except Exception:
        success_hex = "#a8dab5"

    main_win = dialog.parent_window.main_window if hasattr(dialog.parent_window, "main_window") else None
    active_job = main_win.task_manager.game_data if (main_win and hasattr(main_win, "task_manager") and main_win.task_manager) else None
    if not active_job or str(active_job.get("appid")) != str(dialog.appid):
        dialog.validate_btn.set_progress(0.0)

    from utils.color_utils import get_best_foreground_color

    def set_btn_style(base_hex):
        text_hex = get_best_foreground_color(base_hex, dark_color="#121214", light_color="#FFFFFF")
        base_qcolor = QColor(base_hex)
        h, s, v, a = base_qcolor.getHsv()
        val_hover = min(255, int(v * 1.15)) if v > 0 else 30
        val_pressed = int(v * 0.85)
        hover_qcolor = QColor.fromHsv(h, s, val_hover, a)
        pressed_qcolor = QColor.fromHsv(h, s, val_pressed, a)

        from utils.color_utils import get_dark_container_color
        disabled_bg = get_dark_container_color(base_hex)

        _style_header_button(
            dialog.validate_btn,
            background=base_hex, color=text_hex, font_weight="bold",
            hover_background=hover_qcolor.name(), pressed_background=pressed_qcolor.name(),
            focus_border=text_hex, disabled_background=disabled_bg,
            disabled_color="rgba(255, 255, 255, 0.4)",
        )
        palette = dialog.validate_btn.palette()
        palette.setColor(QPalette.ColorRole.Highlight, base_qcolor)
        dialog.validate_btn.setPalette(palette)

    resolved_path = _ensure_dialog_install_path(dialog)
    is_installed = bool(resolved_path and os.path.isdir(resolved_path)) and dialog.game_data.get("is_installed", True)

    branch_bid = _branch_bid(dialog, sel_branch)
    latest_bid = branch_bid or str(
        dialog.game_data.get("latest_buildid") or dialog.game_data.get("buildid") or ""
    )
    operation = decide_validate_operation(
        is_installed=is_installed,
        pinned=False if can_verify_dlc else pinned,
        has_cache=has_cache,
        has_keys=has_keys,
        same_branch=True if can_verify_dlc else same_branch,
        update_available=dialog.game_data.get("update_status") == "update_available",
    )
    dialog._validate_operation = operation
    dialog.validate_btn.setText(
        validate_operation_label(
            operation, branch=sel_branch, branch_bid=branch_bid, latest_bid=latest_bid
        )
    )
    if can_verify_dlc:
        dialog.validate_btn.setToolTip(
            "Verify, repair, or update the selected DLC depots only (base game stays managed by Steam)."
        )
    set_btn_style(accent_hex)


def on_validate_btn_clicked(dialog) -> None:
    parent = getattr(dialog, "parent_window", None)
    if not parent or not hasattr(parent, "_fetch_game_manifest"):
        logger.warning(f"parent_window._fetch_game_manifest unavailable for AppID {dialog.appid}")
        return

    can_verify_dlc = _can_verify_dlc_only(dialog)
    if not can_verify_dlc and not _require_managed_tier(dialog, "install or verify"):
        return

    sel_branch = "public" if can_verify_dlc else (dialog.branch_combo.currentData() or "public" if hasattr(dialog, "branch_combo") else "public")

    # Explicit operation recorded by update_validate_button; the button's
    # current wording is display-only and never inspected here.
    operation = getattr(dialog, "_validate_operation", None)
    if not isinstance(operation, ValidateOperation):
        try:
            operation = ValidateOperation(operation) if operation is not None else None
        except (ValueError, TypeError):
            operation = None
    if operation is None or operation is ValidateOperation.NONE:
        update_validate_button(dialog)
        operation = getattr(dialog, "_validate_operation", None)
        if not isinstance(operation, ValidateOperation) or operation is ValidateOperation.NONE:
            operation = ValidateOperation.VERIFY_REPAIR
    branch_bid = _branch_bid(dialog, sel_branch)
    latest_bid = branch_bid or str(
        dialog.game_data.get("latest_buildid") or dialog.game_data.get("buildid") or ""
    )
    operation_label = validate_operation_label(
        operation, branch=sel_branch, branch_bid=branch_bid, latest_bid=latest_bid
    )

    dialog.validate_btn.set_loading(True)
    dialog.validate_btn.setEnabled(False)
    dialog.validate_btn.setToolTip("Task in progress...")
    dialog.validate_btn.setText(busy_operation_label(operation))
    dialog._validate_click_pending = True
    _arm_stuck_header_failsafe(dialog)

    is_verify_action = is_verify_operation(operation)
    try:
        if operation is ValidateOperation.REFRESH_MANIFESTS:
            parent._fetch_game_manifest(
                dialog.game_data, dialog, branch=sel_branch, download_only=True
            )
        else:
            pinned = dialog.settings.value(f"pin_build/{dialog.appid}", False, type=bool) if dialog.settings else False
            installed_bid = read_installed_build(dialog.appid, settings=dialog.settings) if dialog.settings else ""
            manifests_dir = get_base_path() / "hubcap_manifests"
            specific_zip = manifests_dir / f"accela_fetch_{dialog.appid}_build_{installed_bid}.zip" if installed_bid else None

            local_path_override = None
            if pinned and specific_zip and specific_zip.exists():
                local_path_override = str(specific_zip)

            g_data = dict(dialog.game_data)
            if can_verify_dlc:
                g_data["_dlc_only"] = True
                g_data["_lock_dlc_only"] = True
            if is_verify_action:
                g_data["_is_verify"] = True

            parent._fetch_game_manifest(
                g_data, dialog, branch=sel_branch, download_only=False, local_path_override=local_path_override,
                is_verify=is_verify_action
            )
    except Exception as e:
        logger.error(f"Failed to start manifest fetch/action for AppID {dialog.appid}: {e}", exc_info=True)
        dialog._validate_click_pending = False
        dialog.validate_btn.set_loading(False)
        dialog.validate_btn.setEnabled(True)
        dialog.validate_btn.setText(operation_label)
        dialog.validate_btn.setToolTip("")
        try:
            update_validate_button(dialog)
        except Exception as update_err:
            logger.debug(f"Could not refresh validate button state after fetch error: {update_err}")
        from ui.dialogs.themed_message_box import ThemedMessageBox
        ThemedMessageBox.critical(
            dialog,
            "Operation Failed",
            f"Failed to start task: {e}"
        )


def get_available_depots(dialog) -> dict:
    depots_dict = {}

    if isinstance(dialog.game_data.get("installed_depots"), dict) and dialog.game_data["installed_depots"]:
        depots_dict = dict(dialog.game_data["installed_depots"])
    elif isinstance(dialog.game_data.get("depots"), dict) and dialog.game_data["depots"]:
        depots_dict = dict(dialog.game_data["depots"])

    if not depots_dict and hasattr(dialog, "_cached_build_depots") and dialog._cached_build_depots:
        for bd in dialog._cached_build_depots.values():
            if isinstance(bd, dict):
                for d_id, d_info in bd.items():
                    depots_dict[str(d_id)] = d_info

    if not depots_dict and hasattr(dialog, "builds_cache"):
        try:
            aid = int(dialog.appid) if dialog.appid.isdigit() else 0
            c_builds = dialog.builds_cache.get_builds(aid)
            for b in c_builds:
                if b.get("depots") and isinstance(b["depots"], dict):
                    for d_id, d_info in b["depots"].items():
                        depots_dict[str(d_id)] = d_info
        except Exception as e:
            logger.debug(f"[GameDetails] Could not read the cached build depots: {e}")

    if not depots_dict:
        try:
            from managers.db_manager import DatabaseManager
            from ui.assets import DEPOT_BLACKLIST
            string_blacklist = {str(item) for item in DEPOT_BLACKLIST}
            db = DatabaseManager()
            with db._conn_lock:
                cur = db.conn.cursor()
                cur.execute("SELECT depots_json FROM apps WHERE appid = ?", (dialog.appid,))
                row = cur.fetchone()
                if row and row["depots_json"]:
                    depots_data = db._decompress_depots(row["depots_json"], dialog.appid)
                    if depots_data:
                        depots_dict = {
                            k: v for k, v in depots_data.items()
                            if k not in ("branches", "workshopdepots", "branches_public")
                            and k not in string_blacklist
                            and isinstance(v, dict)
                        }
        except Exception as e:
            logger.debug(f"Depot resolution from DB failed: {e}")

    if not depots_dict:
        acf_path = dialog.game_data.get("appmanifest_path")
        if acf_path and os.path.exists(acf_path):
            try:
                import vdf
                with open(acf_path, "r", encoding="utf-8") as f:
                    vd = vdf.loads(f.read())
                ins_depots = vd.get("AppState", {}).get("InstalledDepots")
                if isinstance(ins_depots, dict) and ins_depots:
                    depots_dict = ins_depots
            except Exception as e:
                logger.debug(f"[GameDetails] Could not read installed depots from {acf_path}: {e}")

    return depots_dict


def on_manual_rollback_clicked(dialog) -> None:
    from ui.dialogs.rollback_dialogs import ManualRollbackDialog
    depots = get_available_depots(dialog)
    dlg = ManualRollbackDialog(
        parent=dialog,
        appid=dialog.appid,
        game_name=dialog.game_data.get("game_name", ""),
        depots_dict=depots,
        accent_color=dialog.accent_color,
    )
    from PyQt6.QtWidgets import QDialog
    if dlg.exec() == QDialog.DialogCode.Accepted:
        trigger_rollback_job(
            dialog,
            dlg.selected_depot_id,
            dlg.selected_build_id,
            dlg.selected_manifest_id,
            pin_build=dlg.should_pin_build
        )


def on_steamdb_history_clicked(dialog) -> None:
    from ui.dialogs.rollback_dialogs import SteamDBHistoryDialog
    dlg = SteamDBHistoryDialog(
        parent=dialog,
        appid=dialog.appid,
        game_name=dialog.game_data.get("game_name", ""),
        accent_color=dialog.accent_color,
    )
    dlg.rollback_requested.connect(
        lambda depot_id, build_id, manifest_id: trigger_rollback_job(
            dialog, depot_id, build_id, manifest_id, pin_build=True
        )
    )
    dlg.exec()


def trigger_rollback_job(dialog, depot_id, build_id: str, manifest_id: str = None, pin_build: bool = True) -> None:
    if isinstance(depot_id, dict):
        depots_map = {str(k): str(v) for k, v in depot_id.items()}
    elif depot_id and manifest_id:
        depots_map = {str(depot_id): str(manifest_id)}
    else:
        ThemedMessageBox.warning(dialog, "Missing Fields", "Please specify Depot ID, Build ID, and Manifest ID.")
        return

    dialog._last_rollback_pin_build = pin_build

    global_manifests_dir = get_base_path() / "manifests"
    global_manifests_dir.mkdir(parents=True, exist_ok=True)

    from utils.manifest_resolver import validate_manifest_identity, write_validated_manifest_bytes

    missing_manifests = {
        did: mid for did, mid in depots_map.items()
        if not (
            (global_manifests_dir / f"{did}_{mid}.manifest").is_file()
            and validate_manifest_identity(
                global_manifests_dir / f"{did}_{mid}.manifest",
                expected_depot_id=did,
                expected_manifest_id=mid,
                allow_zip=True,
            ).valid
        )
    }

    if not missing_manifests:
        do_package_and_submit_manual_job(dialog, None, None, depots_map, build_id, pin_build=pin_build)
        return

    from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
    progress = ThemedProgressDialog(f"Generating {len(missing_manifests)} manifest(s)...", None, 0, len(missing_manifests), dialog)
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setCancelButton(None)
    progress.show()

    def _fetch_thread():
        error_msg = None
        try:
            from core.manifest_provider import generate_single_manifest
            for d_id, m_id in missing_manifests.items():
                mf_dest = global_manifests_dir / f"{d_id}_{m_id}.manifest"
                if mf_dest.is_file() and validate_manifest_identity(
                    mf_dest,
                    expected_depot_id=d_id,
                    expected_manifest_id=m_id,
                    allow_zip=True,
                ).valid:
                    continue
                data, err = generate_single_manifest(d_id, m_id)
                if not data:
                    error_msg = (
                        f"Could not generate manifest for depot {d_id} "
                        f"(GID {m_id}): {err or 'the configured provider returned no data'}"
                    )
                    break
                ok, v_reason, _ = write_validated_manifest_bytes(
                    mf_dest,
                    data,
                    expected_depot_id=d_id,
                    expected_manifest_id=m_id,
                    allow_zip=True,
                    sanitize=True,
                )
                if not ok:
                    error_msg = (
                        f"Generated manifest for depot {d_id} "
                        f"(GID {m_id}) failed validation: {v_reason}"
                    )
                    break
        except Exception as e:
            logger.error(f"Error generating manifests: {e}", exc_info=True)
            error_msg = str(e)

        def _finish_on_main():
            if progress:
                try:
                    progress.close()
                except Exception as e:
                    logger.debug(f"[GameDetails] Could not close the progress dialog: {e}")
            if error_msg:
                ThemedMessageBox.critical(dialog, "Manifest Retrieval Failed", f"Failed to generate the manifest:\n\n{error_msg}")
                return
            do_package_and_submit_manual_job(dialog, None, None, depots_map, build_id, pin_build=pin_build)

        # NOTE: never QTimer.singleShot here — this runs on a worker thread
        # with no event loop, so a singleShot would silently never fire
        # (and strand the modal progress dialog). Route via the bridge.
        from utils.main_thread import post_to_main_thread
        post_to_main_thread(_finish_on_main)

    threading.Thread(target=_fetch_thread, daemon=True).start()


def on_manifest_fetch_completed(dialog, error_msg, src_manifest_path_str, manifest_filename, depot_id, build_id, manifest_id, progress_dialog) -> None:
    if progress_dialog:
        try:
            progress_dialog.close()
        except Exception as e:
            logger.debug(f"[GameDetails] Could not close the manifest progress dialog: {e}")

    if error_msg:
        global_manifests_dir = get_base_path() / "manifests"
        ThemedMessageBox.critical(
            dialog,
            "Manifest Retrieval Failed",
            f"Failed to automatically download the manifest.\n\n"
            f"Error: {error_msg}\n\n"
            f"Please manually place your manifest file '{manifest_filename}' into:\n"
            f"{global_manifests_dir}/\n\n"
            "Then try again."
        )
        return

    src_manifest_path = Path(src_manifest_path_str)
    pin_build = getattr(dialog, "_last_rollback_pin_build", True)
    do_package_and_submit_manual_job(dialog, src_manifest_path, manifest_filename, depot_id, build_id, manifest_id, pin_build=pin_build)


def do_package_and_submit_manual_job(dialog, src_manifest_path, manifest_filename, depot_id, build_id, manifest_id=None, pin_build: bool = True) -> None:
    if isinstance(depot_id, dict):
        depots_map = {str(k): str(v) for k, v in depot_id.items()}
    else:
        depots_map = {str(depot_id): str(manifest_id)}

    global_manifests_dir = get_base_path() / "manifests"
    manifests_dir = get_base_path() / "hubcap_manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    local_zip_path = manifests_dir / f"accela_fetch_{dialog.appid}_branch_manual.zip"

    try:
        with zipfile.ZipFile(local_zip_path, "w", zipfile.ZIP_DEFLATED) as zip_ref:
            for did, mid in depots_map.items():
                mf_name = f"{did}_{mid}.manifest"
                mf_p = global_manifests_dir / mf_name
                if mf_p.exists():
                    zip_ref.write(mf_p, mf_name)
                elif src_manifest_path and manifest_filename == mf_name:
                    zip_ref.write(src_manifest_path, manifest_filename)

        specific_zip_path = manifests_dir / f"accela_fetch_{dialog.appid}_build_{build_id}.zip"
        shutil.copy(local_zip_path, specific_zip_path)

        if dialog.settings:
            dialog.settings.setValue(f"pin_build/{dialog.appid}", pin_build)
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", bool(pin_build))
            stamp_installed_build(dialog.appid, build_id, settings=dialog.settings)
        if hasattr(dialog, "pin_tile") and dialog.pin_tile:
            dialog.pin_tile.setChecked(bool(pin_build))
            dialog.pin_tile.update_state(bool(pin_build), dialog.accent_color)
        if hasattr(dialog, "update_all_tile") and dialog.update_all_tile:
            if pin_build:
                dialog.update_all_tile.setChecked(False)
                dialog.update_all_tile.update_state(False, "#e05a47", active_sub="Include", inactive_sub="Exclude")
                dialog.update_all_tile.setEnabled(False)
            else:
                dialog.update_all_tile.setEnabled(True)
                dialog.update_all_tile.setChecked(True)
                dialog.update_all_tile.update_state(True, dialog.accent_color, active_sub="Include", inactive_sub="Exclude")
    except Exception as e:
        logger.error(f"Failed to create temporary manifest zip: {e}", exc_info=True)
        ThemedMessageBox.critical(dialog, "Error", f"Failed to package manifest file: {e}")
        return

    is_vapor_mode = _is_vapor_mode(dialog)

    if is_vapor_mode:
        from core.native_steam.native_steam_handoff import get_depotcache_dirs
        from core.native_steam.steam_manifest_pinning import set_manifest_ids
        from utils.yaml_config_manager import get_user_config_path

        dest_path = dialog.game_data.get("install_path") or dialog.game_data.get("dest_path") or ""
        depotcache_dirs = get_depotcache_dirs(dest_path)
        for did, mid in depots_map.items():
            mf_name = f"{did}_{mid}.manifest"
            mf_p = global_manifests_dir / mf_name
            if mf_p.exists():
                for ddir in depotcache_dirs:
                    try:
                        ddir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(mf_p, ddir / mf_name)
                    except Exception as ce:
                        logger.warning(f"[NativeRollback] Could not copy manifest to {ddir}: {ce}")

        config_path = get_user_config_path()
        game_name = dialog.game_data.get("game_name", f"App {dialog.appid}")
        comment = f"{game_name} ({dialog.appid}) [Build {build_id}]"
        set_manifest_ids(config_path, depots_map, comment=comment)

        msg = (
            f"<b>Native Steam Rollback Configured!</b><br><br>"
            f"{len(depots_map)} depot(s) locked to Build <b>{build_id}</b> in SLSsteam.<br><br>"
            f"The manifest(s) were seeded into Steam's depotcache.<br><br>"
            f"<i>Steam will apply this build automatically on next launch or update.</i>"
        )
        ThemedMessageBox.information(dialog, "Native Rollback Applied", msg)
        return

    game_data = dialog.game_data.copy()
    game_data["buildid"] = build_id
    game_data["branch"] = "public"
    game_data["_is_rollback"] = True
    for did, mid in depots_map.items():
        game_data.setdefault("manifests", {})[str(did)] = str(mid)

    depots_dict = {}
    try:
        from managers.db_manager import DatabaseManager
        from ui.assets import DEPOT_BLACKLIST
        string_blacklist = {str(item) for item in DEPOT_BLACKLIST}
        db = DatabaseManager()
        with db._conn_lock:
            cur = db.conn.cursor()
            cur.execute("SELECT depots_json FROM apps WHERE appid = ?", (dialog.appid,))
            row = cur.fetchone()
            if row and row["depots_json"]:
                depots_data = db._decompress_depots(row["depots_json"], dialog.appid)
                if depots_data:
                    depots_dict = {
                        k: v for k, v in depots_data.items()
                        if k not in ("branches", "workshopdepots", "branches_public")
                        and k not in string_blacklist
                        and isinstance(v, dict)
                    }
    except Exception as e:
        logger.error(f"Failed to load depots from DB directly for job: {e}", exc_info=True)

    if depots_dict:
        game_data["depots"] = depots_dict
    else:
        game_data.setdefault("depots", {})

    parent = getattr(dialog, "parent_window", None)
    if parent and hasattr(parent, "_submit_job"):
        parent._submit_job(str(local_zip_path), game_data, dialog)
    else:
        logger.warning(f"[ManualJob] Cannot submit job: parent_window._submit_job unavailable")


def build_uninstall_panel(dialog) -> None:
    """Legacy inline drawer builder; unified modal replaces inline panel."""
    pass


def do_standard_uninstall(dialog) -> None:
    """Launch the unified uninstallation modal."""
    parent = getattr(dialog, "parent_window", None)
    if parent and hasattr(parent, "_uninstall_game"):
        parent._uninstall_game(dialog.game_data, dialog, {})


def open_advanced_uninstall(dialog) -> None:
    """Redirects to the unified uninstallation modal."""
    do_standard_uninstall(dialog)


def toggle_uninstall_panel(dialog) -> None:
    """Legacy alias: opens the unified uninstallation modal."""
    do_standard_uninstall(dialog)


def uninstall_scroll_to_bottom(dialog) -> None:
    """Legacy scroll helper kept for backward compatibility."""
    sb = dialog.uninstall_scroll.verticalScrollBar() if hasattr(dialog, "uninstall_scroll") else None
    if sb:
        sb.setValue(sb.maximum())


def do_dlc_uninstall(dialog) -> None:
    """Legacy DLC uninstall handler; unified modal handles DLC selection natively."""
    do_standard_uninstall(dialog)


def on_dlc_only_toggled(dialog, state: bool) -> None:
    if state:
        try:
            from ui.dialogs.dlc_warning_dialog import show_dlc_mode_warning
            show_dlc_mode_warning(dialog)
        except Exception as e:
            logger.warning(f"DLC warning dialog error: {e}")
    if hasattr(dialog, "dlc_tile") and dialog.dlc_tile:
        dialog.dlc_tile.update_state(state, dialog.accent_color)
    if dialog.settings:
        dialog.settings.setValue(f"dlc_only_mode/{dialog.appid}", state)
        try:
            from utils.yaml_config_manager import get_user_config_path
            from utils.dlc_helpers import sync_dlc_only_sls_config
            cp = get_user_config_path()
            if cp.exists():
                sync_dlc_only_sls_config(
                    cp, dialog.appid, dialog.game_data.get("game_name", ""), dialog.game_data
                )
        except Exception as e:
            logger.debug(f"DLC sync error: {e}")
    dialog._refresh_drm_emulation_state()
    dialog.update_title()

    if state:
        try:
            from utils.dlc_helpers import purge_and_sanitize_for_dlc_only, get_saved_depot_selection
            install_path = getattr(dialog, "install_path", None) or dialog.game_data.get("install_path") or ""
            sel = dialog.game_data.get("selected_depots") or get_saved_depot_selection(dialog.appid)
            purge_res = purge_and_sanitize_for_dlc_only(
                dialog.appid,
                dialog.game_data.get("game_name", ""),
                install_path=install_path,
                game_data=dialog.game_data,
                selected_depots=sel,
            )
            logger.info(f"[DLCMode] Sanity purge summary for {dialog.appid}: {purge_res}")
        except Exception as pe:
            logger.error(f"[DLCMode] Error in sanity purge: {pe}", exc_info=True)

        if hasattr(dialog, "sls_tile") and dialog.sls_tile:
            dialog.sls_tile.blockSignals(True)
            dialog.sls_tile.setChecked(False)
            dialog.sls_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Enable SLSonline")
            dialog.sls_tile.setEnabled(False)
            dialog.sls_tile.setToolTip("Not available in DLC-Only mode")
            dialog.sls_tile.blockSignals(False)
        if hasattr(dialog, "sls_input_container") and dialog.sls_input_container:
            dialog.sls_input_container.setVisible(False)
        if hasattr(dialog, "sls_input") and dialog.sls_input:
            dialog.sls_input.setEnabled(False)
        if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
            dialog.netsock_tile.blockSignals(True)
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setToolTip("Not available in DLC-Only mode")
            dialog.netsock_tile.blockSignals(False)
        if hasattr(dialog, "eos_tile") and dialog.eos_tile:
            dialog.eos_tile.blockSignals(True)
            dialog.eos_tile.setChecked(False)
            dialog.eos_tile.update_state(False, dialog.accent_color, active_sub="Remove Proxy", inactive_sub="Enable Proxy")
            dialog.eos_tile.setEnabled(False)
            dialog.eos_tile.setToolTip("Not available in DLC-Only mode")
            dialog.eos_tile.blockSignals(False)
        if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
            dialog.bypass_tile.blockSignals(True)
            dialog.bypass_tile.setChecked(False)
            dialog.bypass_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.bypass_tile.setEnabled(False)
            dialog.bypass_tile.setToolTip("Not available in DLC-Only mode")
            dialog.bypass_tile.blockSignals(False)
        if hasattr(dialog, "ws_tab_btn") and dialog.ws_tab_btn:
            dialog.ws_tab_btn.setVisible(False)
            if hasattr(dialog, "ws_page_index") and dialog.stacked.currentIndex() == dialog.ws_page_index:
                dialog._switch_tab(0)
    else:
        if hasattr(dialog, "sls_tile") and dialog.sls_tile:
            dialog.sls_tile.setEnabled(True)
            dialog.sls_tile.setToolTip("")
        if hasattr(dialog, "sls_input") and dialog.sls_input:
            dialog.sls_input.setEnabled(True)
        if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
            dialog.netsock_tile.setEnabled(True)
            dialog.netsock_tile.setToolTip("")
        if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
            dialog.bypass_tile.setEnabled(True)
            dialog.bypass_tile.setToolTip("")
        init_slsonline_logic(dialog)
        update_eos_btn_state(dialog)
        if hasattr(dialog, "ws_tab_btn") and dialog.ws_tab_btn:
            is_vapor = _is_vapor_mode(dialog)
            if getattr(dialog, "_has_workshop", False) and not is_vapor:
                dialog.ws_tab_btn.setVisible(True)


def update_eos_btn_state(dialog) -> None:
    from utils.game_modes import is_standalone_game
    if is_standalone_game(dialog.game_data):
        stand_tip = "Unavailable for Standalone / Custom Folder games"
        for attr in ("sls_tile", "netsock_tile", "eos_tile", "bypass_tile", "eos_exp_tile"):
            tile = getattr(dialog, attr, None)
            if tile:
                tile.setEnabled(False)
                tile.setToolTip(stand_tip)
        if hasattr(dialog, "sls_input") and dialog.sls_input:
            dialog.sls_input.setEnabled(False)
        return

    from utils.game_modes import TIER_DLC_ONLY
    if _game_tier(dialog) == TIER_DLC_ONLY:
        if hasattr(dialog, "eos_tile") and dialog.eos_tile:
            dialog.eos_tile.setEnabled(False)
            dialog.eos_tile.setToolTip("Not available in DLC-Only mode")
        if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setToolTip("Not available in DLC-Only mode")
        if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
            dialog.bypass_tile.setEnabled(False)
            dialog.bypass_tile.setToolTip("Not available in DLC-Only mode")
        if hasattr(dialog, "eos_exp_tile") and dialog.eos_exp_tile:
            dialog.eos_exp_tile.setEnabled(False)
            dialog.eos_exp_tile.setToolTip("Not available in DLC-Only mode")
        return

    install_path = _ensure_dialog_install_path(dialog)

    # EOS status requires an existing installation folder
    if not install_path or not os.path.exists(install_path):
        if hasattr(dialog, "eos_tile") and dialog.eos_tile:
            dialog.eos_tile.setVisible(False)
        if hasattr(dialog, "eos_exp_tile") and dialog.eos_exp_tile:
            dialog.eos_exp_tile.setVisible(False)
        status = "none"
    else:
        from utils.eos_detector import EOSDetector
        status = EOSDetector.get_proxy_status(install_path)

    is_sls_active = dialog.sls_tile.isChecked() if hasattr(dialog, "sls_tile") else False

    # One row: SLSonline · Id · Netsock · EOS Proxy · Bypass
    if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
        dialog.netsock_tile.setVisible(True)
    if hasattr(dialog, "eos_tile") and dialog.eos_tile:
        dialog.eos_tile.setVisible(status != "none")
    if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
        dialog.bypass_tile.setVisible(True)
    if hasattr(dialog, "eos_exp_tile") and dialog.eos_exp_tile:
        dialog.eos_exp_tile.setVisible(False)  # EOS Experimental is not available yet

    # Update EOS Proxy button state if applicable
    if status != "none" and hasattr(dialog, "eos_tile") and dialog.eos_tile:
        if status == "active":
            dialog.eos_tile.setEnabled(True)
            dialog.eos_tile.update_state(True, dialog.accent_color, active_sub="Remove Proxy", inactive_sub="Enable Proxy")
            dialog.eos_tile.setToolTip("Epic Online Services proxy is active. Click to remove proxy and restore original DLL.")
        elif status == "stale":
            dialog.eos_tile.setEnabled(True)
            dialog.eos_tile.update_state(True, dialog.accent_color, active_sub="Reapply Proxy", inactive_sub="Reapply Proxy", custom_color="#F59E0B")
            dialog.eos_tile.setToolTip("Game was updated with unpatched EOS binaries. Click to reapply Epic Online Services proxy.")
        else:
            if not is_sls_active:
                dialog.eos_tile.setEnabled(False)
                dialog.eos_tile.update_state(False, dialog.accent_color, active_sub="Remove Proxy", inactive_sub="Enable SLSonline")
                dialog.eos_tile.setToolTip("Activate SLSonline first to enable EOS Proxy.")
            else:
                dialog.eos_tile.setEnabled(True)
                dialog.eos_tile.update_state(False, dialog.accent_color, active_sub="Remove Proxy", inactive_sub="Enable Proxy")
                dialog.eos_tile.setToolTip("Apply Epic Online Services proxy DLL.")

    # Always update Netsock and Bypass states
    from utils.yaml_config_manager import (
        get_user_config_path, get_launch_option, extract_bypass_exe,
        is_slssteam_config_management_enabled,
    )
    cfg_path = get_user_config_path()
    cfg_ready = is_slssteam_config_management_enabled() and cfg_path.exists()
    cur_opt = get_launch_option(cfg_path, str(dialog.appid)) if cfg_path.exists() else None
    is_netsock_configured = bool(cur_opt and "netsock.so" in cur_opt)
    bypass_exe = extract_bypass_exe(cur_opt)
    is_bypass_configured = bool(cur_opt and bypass_exe)

    if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
        if not cfg_ready:
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Unavailable")
            dialog.netsock_tile.setToolTip("Requires SLSsteam config management and an existing config.yaml.")
        elif not is_sls_active:
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Enable SLSonline")
            dialog.netsock_tile.setToolTip("Activate SLSonline first to enable Netsock.")
        elif is_bypass_configured:
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.netsock_tile.setToolTip("Disable Launcher Bypass before enabling Netsock.")
        else:
            dialog.netsock_tile.setEnabled(True)
            dialog.netsock_tile.setChecked(is_netsock_configured)
            dialog.netsock_tile.update_state(
                is_netsock_configured,
                dialog.accent_color,
                active_sub="Active",
                inactive_sub="Inactive"
            )
            if is_netsock_configured:
                dialog.netsock_tile.setToolTip("Netsock LD_AUDIT patch active for multiplayer sockets. Click to disable.")
            else:
                dialog.netsock_tile.setToolTip("Enable Netsock LD_AUDIT patch for Steam Networking Sockets.")

    if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
        if not cfg_ready:
            dialog.bypass_tile.setEnabled(False)
            dialog.bypass_tile.setChecked(False)
            dialog.bypass_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Unavailable")
            dialog.bypass_tile.setToolTip("Requires SLSsteam config management and an existing config.yaml.")
        elif is_netsock_configured:
            dialog.bypass_tile.setEnabled(False)
            dialog.bypass_tile.setChecked(False)
            dialog.bypass_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.bypass_tile.setToolTip("Disable Netsock before enabling Launcher Bypass.")
        elif is_bypass_configured:
            dialog.bypass_tile.setEnabled(True)
            dialog.bypass_tile.setChecked(True)
            dialog.bypass_tile.update_state(True, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.bypass_tile.setToolTip(f"Launcher bypass active: $PWD/{bypass_exe}\nClick to change or clear.")
        else:
            has_folder = bool(install_path and os.path.isdir(install_path))
            if not has_folder:
                dialog.bypass_tile.setEnabled(False)
                dialog.bypass_tile.setChecked(False)
                dialog.bypass_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
                dialog.bypass_tile.setToolTip("Game folder not found on disk.")
            else:
                dialog.bypass_tile.setEnabled(True)
                dialog.bypass_tile.setChecked(False)
                dialog.bypass_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
                dialog.bypass_tile.setToolTip("Bypass third-party launcher for this game.")


def on_netsock_btn_clicked(dialog) -> None:
    from utils.yaml_config_manager import (
        get_user_config_path, get_launch_option, add_launch_option,
        remove_launch_option, ensure_netsock_binary, get_netsock_so_launch_path,
        extract_bypass_exe, is_slssteam_config_management_enabled,
    )
    from ui.dialogs.themed_message_box import ThemedMessageBox
    if not is_slssteam_config_management_enabled() or dialog.appid in ("0", "N/A", "unknown", "480"):
        ThemedMessageBox.warning(dialog, "Unavailable", "SLSsteam config management is not enabled for this game.")
        update_eos_btn_state(dialog)
        return
    config = get_user_config_path()
    if not config.exists():
        ThemedMessageBox.warning(dialog, "Error", f"SLSsteam config.yaml not found at {config}")
        update_eos_btn_state(dialog)
        return

    cur_opt = get_launch_option(config, str(dialog.appid))
    if cur_opt and extract_bypass_exe(cur_opt):
        from ui.dialogs.themed_message_box import ThemedMessageBox
        ThemedMessageBox.warning(dialog, "Bypass Active", "Disable Launcher Bypass before enabling Netsock.")
        dialog.netsock_tile.setChecked(False)
        return

    is_currently_active = bool(cur_opt and "netsock.so" in cur_opt)

    if not is_currently_active:
        from ui.dialogs.themed_message_box import ThemedMessageBox
        reply = ThemedMessageBox.warning(
            dialog,
            "Netsock Compatibility Warning",
            "Netsock injects via LD_AUDIT for Steam Networking Sockets multiplayer.\n\n"
            "⚠️ Notice: This may not work with Easy Anti-Cheat (EAC) games or titles with strict anti-cheat.\n\n"
            "Do you want to enable Netsock for this game?",
            buttons=ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            default_button=ThemedMessageBox.StandardButton.Yes,
        )
        if reply != ThemedMessageBox.StandardButton.Yes:
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            return

        ensure_netsock_binary()
        launch_path = get_netsock_so_launch_path()
        cmd = f'"env LD_AUDIT=\\"{launch_path}\\" %command%"'
        if add_launch_option(config, str(dialog.appid), cmd):
            dialog.netsock_tile.setChecked(True)
            dialog.netsock_tile.update_state(True, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.netsock_tile.setToolTip("Netsock LD_AUDIT patch active. Click to disable.")
            ThemedMessageBox.information(dialog, "Netsock Enabled", "Netsock multiplayer patch has been enabled for this game.")
        else:
            ThemedMessageBox.warning(dialog, "Error", "Failed to write LaunchOptions to config.yaml.")
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
    else:
        from ui.dialogs.themed_message_box import ThemedMessageBox
        if remove_launch_option(
            config,
            str(dialog.appid),
            markers=("netsock.so", "LD_AUDIT", "#assella-bypass"),
        ):
            dialog.netsock_tile.setChecked(False)
            dialog.netsock_tile.update_state(False, dialog.accent_color, active_sub="Active", inactive_sub="Inactive")
            dialog.netsock_tile.setToolTip("Enable Netsock LD_AUDIT patch for Steam Networking Sockets.")
            ThemedMessageBox.information(dialog, "Netsock Disabled", "Netsock multiplayer patch has been removed for this game.")
        else:
            ThemedMessageBox.warning(dialog, "Error", "Failed to remove LaunchOptions from config.yaml.")

    update_eos_btn_state(dialog)


def on_bypass_btn_clicked(dialog) -> None:
    from utils.yaml_config_manager import (
        get_user_config_path, get_launch_option,
        set_bypass_exe, remove_bypass, extract_bypass_exe,
        is_slssteam_config_management_enabled
    )
    from ui.dialogs.game_details.bypass_picker_dialog import BypassPickerDialog
    from ui.dialogs.themed_message_box import ThemedMessageBox

    if not is_slssteam_config_management_enabled() or dialog.appid in ("0", "N/A", "unknown", "480"):
        ThemedMessageBox.warning(dialog, "Unavailable", "SLSsteam config management is not enabled for this game.")
        update_eos_btn_state(dialog)
        return

    config = get_user_config_path()
    if not config.exists():
        ThemedMessageBox.warning(dialog, "Error", f"SLSsteam config.yaml not found at {config}")
        update_eos_btn_state(dialog)
        return

    cur_opt = get_launch_option(config, str(dialog.appid))
    if cur_opt and "netsock.so" in cur_opt:
        ThemedMessageBox.warning(dialog, "Netsock Active", "Disable Netsock before configuring Launcher Bypass.")
        update_eos_btn_state(dialog)
        return

    current_bypass_exe = extract_bypass_exe(cur_opt)

    install_path = _ensure_dialog_install_path(dialog)

    if (not install_path or not os.path.isdir(install_path)) and not current_bypass_exe:
        ThemedMessageBox.warning(dialog, "Folder Not Found", "Game installation folder could not be located on disk.")
        update_eos_btn_state(dialog)
        return

    picker = BypassPickerDialog(
        parent=dialog,
        install_path=install_path,
        current_exe=current_bypass_exe,
        accent_color=dialog.accent_color,
    )
    picker.exec()

    if picker.result_action == "select" and picker.selected_exe:
        if set_bypass_exe(config, str(dialog.appid), picker.selected_exe):
            ThemedMessageBox.information(
                dialog,
                "Launcher Bypass Enabled",
                f"Launcher bypass enabled for this game:\n\n{picker.selected_exe}"
            )
        else:
            ThemedMessageBox.warning(dialog, "Error", "Failed to write LaunchOptions to config.yaml.")
    elif picker.result_action == "clear":
        if remove_bypass(config, str(dialog.appid)):
            ThemedMessageBox.information(
                dialog,
                "Launcher Bypass Cleared",
                "Launcher bypass has been removed for this game."
            )
        else:
            ThemedMessageBox.warning(dialog, "Error", "Failed to remove LaunchOptions from config.yaml.")

    update_eos_btn_state(dialog)


def on_eos_btn_clicked(dialog) -> None:
    install_path = dialog.game_data.get("install_path")
    if not install_path or not os.path.exists(install_path):
        return

    from utils.eos_detector import EOSDetector
    status = EOSDetector.get_proxy_status(install_path)
    if status == "none":
        return

    try:
        if status == "active":
            success = EOSDetector.remove_proxy(install_path)
            if success:
                ThemedMessageBox.information(dialog, "EOS Proxy", "Epic Online Services proxy removed successfully.")
            else:
                ThemedMessageBox.warning(dialog, "EOS Proxy", "Failed to remove Epic Online Services proxy.")
        elif status == "stale":
            success = EOSDetector.apply_proxy(install_path)
            if success:
                ThemedMessageBox.information(dialog, "EOS Proxy", "Epic Online Services proxy reapplied successfully.")
            else:
                ThemedMessageBox.warning(dialog, "EOS Proxy", "Failed to reapply Epic Online Services proxy.")
        else:
            success = EOSDetector.apply_proxy(install_path)
            if success:
                ThemedMessageBox.information(dialog, "EOS Proxy", "Epic Online Services proxy enabled successfully.")
            else:
                from utils.eos_detector import ensure_eos_proxy_dll
                proxy_src = ensure_eos_proxy_dll()
                if not proxy_src or not proxy_src.exists():
                    ThemedMessageBox.critical(dialog, "Error", "EOS proxy DLL (EOSSDK-Win64-Shipping.dll) could not be found or downloaded.")
                else:
                    ThemedMessageBox.warning(dialog, "EOS Proxy", "No target EOSSDK-Win64-Shipping.dll found to replace.")
    except Exception as e:
        logger.error(f"Failed to toggle EOS Proxy: {e}", exc_info=True)
        ThemedMessageBox.critical(dialog, "Error", f"Failed to toggle EOS Proxy:\n{e}")

    update_eos_btn_state(dialog)


def init_slsonline_logic(dialog) -> None:
    if not getattr(dialog, "_sls_signals_wired", False):
        dialog.eos_tile.clicked.connect(lambda: on_eos_btn_clicked(dialog))
        dialog.netsock_tile.clicked.connect(lambda: on_netsock_btn_clicked(dialog))
        if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
            dialog.bypass_tile.clicked.connect(lambda: on_bypass_btn_clicked(dialog))
        dialog._sls_signals_wired = True

    if is_slssteam_config_management_enabled() and dialog.appid not in ("0", "N/A", "unknown", "480"):
        config = get_user_config_path()
        if config.exists():
            def _apply_split_style(checked):
                # The Id field is its own box now, so no joined styling.
                dialog.sls_tile.update_state(checked, dialog.accent_color)

            def _refresh_sls_state():
                existing = get_fake_appid(config, dialog.appid) if config.exists() else None
                global_all_online = bool(config.exists() and get_fake_appid(config, "0") == "480")

                dialog.sls_tile.blockSignals(True)
                if existing:
                    dialog.sls_tile.setChecked(True)
                    _apply_split_style(True)
                    dialog.sls_input.setText(existing)
                    dialog.sls_input.setReadOnly(False)
                    dialog.sls_input_container.setVisible(True)
                    dialog.sls_tile.setToolTip("Game-specific SLSonline Fake AppID")
                elif global_all_online:
                    dialog.sls_tile.setChecked(True)
                    _apply_split_style(True)
                    dialog.sls_input.setText("480")
                    dialog.sls_input.setReadOnly(True)
                    dialog.sls_input_container.setVisible(True)
                    dialog.sls_tile.setToolTip("SLSonline is enabled globally for all unowned games (0: 480). Manage in Settings → SLS.")
                else:
                    dialog.sls_tile.setChecked(False)
                    _apply_split_style(False)
                    dialog.sls_input.setText("480")
                    dialog.sls_input.setReadOnly(False)
                    dialog.sls_input_container.setVisible(False)
                    dialog.sls_tile.setToolTip("")
                dialog.sls_tile.blockSignals(False)
                update_eos_btn_state(dialog)

            _refresh_sls_state()

            def _tog(checked):
                cur_global = bool(config.exists() and get_fake_appid(config, "0") == "480")
                cur_existing = get_fake_appid(config, dialog.appid) if config.exists() else None
                if cur_global and not cur_existing:
                    dialog.sls_tile.blockSignals(True)
                    dialog.sls_tile.setChecked(True)
                    _apply_split_style(True)
                    dialog.sls_tile.blockSignals(False)
                    from ui.dialogs.settings import SettingsDialog
                    SettingsDialog(dialog, initial_tab="SLS").exec()
                    _refresh_sls_state()
                    return

                _apply_split_style(checked)
                dialog.sls_input_container.setVisible(checked)
                dialog.sls_input.setReadOnly(False)
                fid = dialog.sls_input.text().strip() or "480"
                name = dialog.game_data.get("game_name", "Unknown")
                if checked:
                    cur = get_fake_appid(config, dialog.appid)
                    if cur:
                        remove_fake_app_id(config, dialog.appid, cur)
                    add_fake_app_id(config, dialog.appid, name, fid)
                else:
                    cur = get_fake_appid(config, dialog.appid)
                    if cur:
                        remove_fake_app_id(config, dialog.appid, cur)
                    from utils.yaml_config_manager import get_launch_option, remove_launch_option
                    cur_opt = get_launch_option(config, str(dialog.appid))
                    if cur_opt and "netsock.so" in cur_opt:
                        remove_launch_option(
                            config,
                            str(dialog.appid),
                            markers=("netsock.so", "LD_AUDIT", "#assella-bypass"),
                        )
                        if hasattr(dialog, "netsock_tile"):
                            dialog.netsock_tile.setChecked(False)
                update_eos_btn_state(dialog)

            def _fin():
                if dialog.sls_tile.isChecked() and not dialog.sls_input.isReadOnly():
                    fid = dialog.sls_input.text().strip() or "480"
                    name = dialog.game_data.get("game_name", "Unknown")
                    cur = get_fake_appid(config, dialog.appid)
                    if cur != fid:
                        if cur:
                            remove_fake_app_id(config, dialog.appid, cur)
                        add_fake_app_id(config, dialog.appid, name, fid)

            if not getattr(dialog, "_sls_input_signals_wired", False):
                dialog.sls_tile.clicked.connect(_tog)
                dialog.sls_input.editingFinished.connect(_fin)
                dialog._sls_input_signals_wired = True
    else:
        dialog.sls_tile.setEnabled(False)
        dialog.sls_tile.update_state(False, dialog.accent_color)
        dialog.sls_input.setEnabled(False)

    update_eos_btn_state(dialog)

    from utils.game_modes import is_standalone_game
    if is_standalone_game(dialog.game_data):
        stand_tip = "Unavailable for Standalone / Custom Folder games"
        if hasattr(dialog, "sls_tile") and dialog.sls_tile:
            dialog.sls_tile.setEnabled(False)
            dialog.sls_tile.setToolTip(stand_tip)
        if hasattr(dialog, "sls_input") and dialog.sls_input:
            dialog.sls_input.setEnabled(False)
        if hasattr(dialog, "netsock_tile") and dialog.netsock_tile:
            dialog.netsock_tile.setEnabled(False)
            dialog.netsock_tile.setToolTip(stand_tip)
        if hasattr(dialog, "eos_tile") and dialog.eos_tile:
            dialog.eos_tile.setEnabled(False)
            dialog.eos_tile.setToolTip(stand_tip)
        if hasattr(dialog, "bypass_tile") and dialog.bypass_tile:
            dialog.bypass_tile.setEnabled(False)
            dialog.bypass_tile.setToolTip(stand_tip)
        if hasattr(dialog, "eos_exp_tile") and dialog.eos_exp_tile:
            dialog.eos_exp_tile.setEnabled(False)
            dialog.eos_exp_tile.setToolTip(stand_tip)
    else:
        from utils.game_modes import TIER_DLC_ONLY
        if _game_tier(dialog) == TIER_DLC_ONLY:
            dialog.sls_tile.setEnabled(False)
            dialog.sls_tile.setToolTip("Not available in DLC-Only mode")
            dialog.sls_input.setEnabled(False)
            dialog.eos_tile.setEnabled(False)
            dialog.eos_tile.setToolTip("Not available in DLC-Only mode")


def on_status_btn_clicked(dialog) -> None:
    if _is_vapor_mode(dialog):
        return
    if dialog.parent_window and hasattr(dialog.parent_window, "game_manager") and dialog.parent_window.game_manager:
        dialog.status_tile.setEnabled(False)
        update_status_ui(dialog, "checking")
        load_branches_async(dialog, force_refresh=True)
        dialog._check_click_pending = True
        _arm_stuck_header_failsafe(dialog)
        dialog.parent_window.game_manager.check_single_game_update(dialog.appid)


def update_status_ui(dialog, status) -> None:
    ac = dialog.accent_color
    last_chk = get_last_checked(dialog)
    sub = last_chk if last_chk != "Never" else "Click to check"

    from utils.color_utils import get_semantic_colors
    sem_colors = get_semantic_colors(ac)
    is_vm = _is_vapor_mode(dialog, status)
    _status_line = {
        "update_available": "Update available",
        "up_to_date": "Up to date",
        "checking": "Checking…",
    }.get(str(status or ""), "Managed by Steam" if is_vm else "")
    if is_vm:
        title = "AT0-M"
        sub = "Updates Managed by Steam"
        dialog.status_tile.title_lbl.setText(title)
        dialog.status_tile.sub_lbl.setText(sub)
        dialog.status_tile.setToolTip("AT0-M games are updated natively by the Steam client. Update checks are disabled in ASSella.")

        tonal_bg = "rgba(186, 104, 200, 0.22)"
        tonal_hover = "rgba(186, 104, 200, 0.32)"
        border_color = "rgba(206, 147, 216, 0.45)"
        purple_text = "#E1BEE7"

        dialog.status_tile.setChecked(True)
        dialog.status_tile._is_active = True
        dialog.status_tile._current_text_color = purple_text
        if dialog.status_tile.isVisible():
            dialog.status_tile.setStyleSheet(f"""
                QPushButton {{
                    background-color: {tonal_bg};
                    border: 1px solid {border_color};
                    border-radius: 8px;
                }}
                QPushButton:hover {{
                    background-color: {tonal_hover};
                    border: 1px solid rgba(225, 190, 231, 0.6);
                }}
                QPushButton:disabled {{
                    background-color: rgba(255, 255, 255, 0.02);
                    border: 1px solid rgba(255, 255, 255, 0.04);
                }}
            """)
            dialog.status_tile.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {purple_text}; background: transparent;")
            dialog.status_tile.sub_lbl.setStyleSheet("font-size: 7.5pt; font-style: italic; color: rgba(225, 190, 231, 0.85); background: transparent;")
        dialog.status_tile.setEnabled(False)
        if hasattr(dialog, "check_updates_btn") and dialog.check_updates_btn:
            dialog.check_updates_btn.setEnabled(False)
            dialog.check_updates_btn.setToolTip("AT0-M games are updated natively by the Steam client.")
        refresh_details_aside(dialog)
        refresh_status_line(dialog, _status_line)
        update_validate_button(dialog)
        return

    if status == "update_available":
        dialog.status_tile.title_lbl.setText("UPDATE")
        dialog.status_tile.sub_lbl.setText(sub)
        dialog.status_tile.update_state(True, sem_colors["warning"], active_sub=sub)
        dialog.status_tile.setEnabled(True)

    elif status == "up_to_date":
        title = "UP TO DATE"
        dialog.status_tile.title_lbl.setText(title)
        dialog.status_tile.sub_lbl.setText(sub)

        tonal_bg = "rgba(46, 125, 50, 0.22)"
        tonal_hover = "rgba(46, 125, 50, 0.32)"
        border_color = "rgba(129, 199, 132, 0.35)"
        mint_text = "#A8F5B8"

        dialog.status_tile.setChecked(True)
        dialog.status_tile._is_active = True
        dialog.status_tile._current_text_color = mint_text
        if dialog.status_tile.isVisible():
            dialog.status_tile.setStyleSheet(f"""
                QPushButton {{
                    background-color: {tonal_bg};
                    border: 1px solid {border_color};
                    border-radius: 8px;
                }}
                QPushButton:hover {{
                    background-color: {tonal_hover};
                    border: 1px solid rgba(168, 245, 184, 0.6);
                }}
                QPushButton:disabled {{
                    background-color: rgba(255, 255, 255, 0.02);
                    border: 1px solid rgba(255, 255, 255, 0.04);
                }}
            """)
            dialog.status_tile.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {mint_text}; background: transparent;")
            dialog.status_tile.sub_lbl.setStyleSheet("font-size: 7.5pt; font-style: italic; color: rgba(168, 245, 184, 0.85); background: transparent;")
        dialog.status_tile.sub_lbl.setText(sub)
        dialog.status_tile.setEnabled(True)

    elif status == "checking":
        title = "CHECKING..."
        sub = "Checking Steam API..."
        dialog.status_tile.title_lbl.setText(title)
        dialog.status_tile.sub_lbl.setText(sub)
        dialog.status_tile.update_state(True, sem_colors["info"], active_sub=sub)
        dialog.status_tile.setEnabled(False)

    else:
        title = "STATUS UNKNOWN"
        sub = "Click to check"
        dialog.status_tile.title_lbl.setText(title)
        dialog.status_tile.sub_lbl.setText(sub)
        dialog.status_tile.update_state(False, ac, inactive_sub=sub)
        dialog.status_tile.setEnabled(True)

    if hasattr(dialog, "check_updates_btn") and dialog.check_updates_btn:
        dialog.check_updates_btn.setEnabled(status != "checking")
        if status != "checking":
            dialog.check_updates_btn.setToolTip("Check Steam for updates")
    refresh_details_aside(dialog)
    refresh_status_line(dialog, _status_line)
    update_validate_button(dialog)


def on_status_changed(dialog, changed_appid, new_status) -> None:
    if str(changed_appid) != str(dialog.appid):
        return
    if _is_vapor_mode(dialog, new_status):
        new_status = "at0m"
    dialog.game_data["update_status"] = new_status
    if new_status != "checking":
        if hasattr(dialog, "_check_click_pending"):
            dialog._check_click_pending = False
        if not getattr(dialog, "_validate_click_pending", False):
            timer = getattr(dialog, "_stuck_header_failsafe_timer", None)
            if timer is not None:
                timer.stop()
    update_status_ui(dialog, new_status)



def on_pin_build_toggled(dialog, pinned: bool) -> None:
    from utils.game_modes import TIER_DLC_ONLY
    if pinned and _game_tier(dialog) == TIER_DLC_ONLY:
        res = ThemedMessageBox.warning(
            dialog,
            "Pin Build Warning",
            f"'{dialog.game_data.get('game_name', 'This game')}' is currently in DLC-Only mode.\n\n"
            "Pinning a build for a DLC-only game is typically not required and may freeze manifest tracking.\n\n"
            "Are you sure you want to enable Pin Build?",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        )
        if res != ThemedMessageBox.StandardButton.Yes:
            if hasattr(dialog, "pin_tile") and dialog.pin_tile:
                dialog.pin_tile.blockSignals(True)
                dialog.pin_tile.setChecked(False)
                dialog.pin_tile.update_state(False, dialog.accent_color)
                dialog.pin_tile.blockSignals(False)
            return

    if hasattr(dialog, "pin_tile") and dialog.pin_tile:
        dialog.pin_tile.update_state(pinned, dialog.accent_color)
    if dialog.settings:
        dialog.settings.setValue(f"pin_build/{dialog.appid}", pinned)

    if pinned:
        dialog.game_data["update_status"] = "up_to_date"
        try:
            from utils.update_status_cache import get_update_cache
            get_update_cache().set_status(dialog.appid, "up_to_date")
            get_update_cache().save_async()
            if dialog.parent_window and hasattr(dialog.parent_window, "game_manager") and dialog.parent_window.game_manager:
                dialog.parent_window.game_manager.game_update_status_changed.emit(dialog.appid, "up_to_date")
        except Exception as e:
            logger.debug(f"[GameDetails] Could not record the up-to-date status: {e}")

        if hasattr(dialog, "update_all_tile") and dialog.update_all_tile:
            dialog.update_all_tile.setChecked(False)
            dialog.update_all_tile.update_state(False, "#e05a47", active_sub="Include", inactive_sub="Exclude")
            dialog.update_all_tile.setEnabled(False)
        if dialog.settings:
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", True)

        try:
            from core.morrenus_api import get_manifest_zip_path
            manifests_dir = get_base_path() / "hubcap_manifests"
            installed_bid = read_installed_build(dialog.appid, settings=dialog.settings) if dialog.settings else ""
            installed_branch = dialog.settings.value(f"installed_branch/{dialog.appid}", "public", type=str) if dialog.settings else "public"
            if installed_bid:
                specific_zip = manifests_dir / f"accela_fetch_{dialog.appid}_build_{installed_bid}.zip"
                if not specific_zip.exists():
                    default_zip = get_manifest_zip_path(dialog.appid, installed_branch)
                    if default_zip.exists():
                        import shutil
                        shutil.copy(default_zip, specific_zip)
                        logger.info(f"Duplicated {default_zip.name} (branch '{installed_branch}') to {specific_zip.name} on pin build activation.")
                    else:
                        logger.warning(
                            f"Pin build: no cached bundle for branch '{installed_branch}' ({default_zip.name}); "
                            f"no pinned snapshot created."
                        )
        except Exception as e:
            logger.warning(f"Failed to duplicate manifest zip on pin build activation: {e}")
    else:
        is_vapor_mode = _is_vapor_mode(dialog)
        if is_vapor_mode:
            try:
                from core.native_steam.steam_manifest_pinning import remove_manifest_ids, get_manifest_ids
                from utils.yaml_config_manager import get_user_config_path
                cp = get_user_config_path()
                if cp.exists():
                    current_pins = get_manifest_ids(cp)
                    raw_deps = dialog.game_data.get("depots")
                    game_depots = set(str(d) for d in (raw_deps.keys() if isinstance(raw_deps, dict) else (raw_deps or [])))
                    game_depots.add(str(dialog.appid))
                    to_remove = [d for d in current_pins if d in game_depots]
                    if to_remove:
                        remove_manifest_ids(cp, to_remove)
                        logger.info(f"[NativeRollback] Unpinned native manifests for {dialog.appid}: {to_remove}")
            except Exception as e:
                logger.error(f"[NativeRollback] Failed to unpin manifests: {e}")

        if hasattr(dialog, "update_all_tile") and dialog.update_all_tile:
            dialog.update_all_tile.setEnabled(True)
            dialog.update_all_tile.setChecked(True)
            dialog.update_all_tile.update_state(True, dialog.accent_color, active_sub="Include", inactive_sub="Exclude")
        if dialog.settings:
            dialog.settings.setValue(f"exclude_from_update_all/{dialog.appid}", False)

        if dialog.parent_window and hasattr(dialog.parent_window, "_update_pending_updates_ui"):
            dialog.parent_window._update_pending_updates_ui()

        if hasattr(dialog, "_on_status_btn_clicked"):
            dialog._on_status_btn_clicked()
        else:
            on_status_btn_clicked(dialog)

    if hasattr(dialog, "_update_validate_button"):
        dialog._update_validate_button()
    else:
        update_validate_button(dialog)


def reconstruct_manifests_from_depotcache(dialog) -> None:
    install_path = dialog.game_data.get("install_path")
    if not install_path:
        return
    try:
        path = Path(install_path).resolve()
        depotcache_dir = path.parents[1] / "depotcache"
        if not (depotcache_dir.exists() and depotcache_dir.is_dir()):
            local_depotcache = path / "depotcache"
            if local_depotcache.exists() and local_depotcache.is_dir():
                depotcache_dir = local_depotcache
            else:
                return

        # The depotcache is shared by every Steam library game, so only
        # manifests for depots known to belong to *this* game may be
        # imported; anything else is another game's file. Known manifests
        # (already recorded, or pinned by the installed-depot record) are
        # never overwritten, and a depot with several cached manifests is
        # ambiguous -- skip it rather than guess.
        gd = dialog.game_data
        known_ids = set()
        for key in ("installed_depots", "depots"):
            records = gd.get(key)
            if isinstance(records, dict):
                known_ids.update(str(k) for k in records.keys())
        selected = gd.get("selected_depots")
        if isinstance(selected, (list, tuple, set, frozenset)):
            known_ids.update(str(s) for s in selected if isinstance(s, (str, int)))
        if not known_ids:
            return

        existing = gd.get("manifests") if isinstance(gd.get("manifests"), dict) else {}
        installed_manifests = {}
        installed_records = gd.get("installed_depots")
        if isinstance(installed_records, dict):
            for did, info in installed_records.items():
                if isinstance(info, dict) and info.get("manifest"):
                    installed_manifests[str(did)] = str(info["manifest"])

        by_depot: dict = {}
        for f in depotcache_dir.glob("*.manifest"):
            parts = f.name.replace(".manifest", "").split("_")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                if parts[0] in known_ids:
                    by_depot.setdefault(parts[0], set()).add(parts[1])

        manifests_map = {}
        for depot_id, manifest_ids in by_depot.items():
            if depot_id in existing or depot_id in installed_manifests:
                continue
            if len(manifest_ids) != 1:
                logger.debug(
                    f"Skipping ambiguous depotcache manifests for depot {depot_id}: {sorted(manifest_ids)}"
                )
                continue
            manifests_map[depot_id] = next(iter(manifest_ids))

        if manifests_map:
            if not isinstance(gd.get("manifests"), dict):
                gd["manifests"] = {}
            gd["manifests"].update(manifests_map)
            logger.info(f"Reconstructed {len(manifests_map)} manifests from depotcache: {manifests_map}")
    except Exception as e:
        logger.warning(f"Failed to reconstruct manifests from depotcache: {e}")


def get_installed_buildid(dialog) -> str:
    """Resolve the installed build id and record it on the dialog.

    Order: the stamped record (branch-scoped, then flat), Steam's appmanifest,
    the dialog's own metadata, then the manifest metadata cache.
    """
    if dialog.settings and dialog.appid:
        saved = read_installed_build(dialog.appid, settings=dialog.settings)
        if saved:
            dialog.game_data["buildid"] = saved
            return saved

    acf_bid = read_acf_build(dialog.appid, dialog.game_data) if dialog.appid else ""
    if acf_bid:
        dialog.game_data["buildid"] = acf_bid
        return acf_bid

    bid = str(dialog.game_data.get("buildid") or "").strip()
    if bid and bid.isdigit() and bid != "0":
        return bid

    if dialog.appid and dialog.appid not in ("0", "N/A", "unknown"):
        try:
            import json

            meta_path = get_base_path() / "metadata" / f"{dialog.appid}.json"
            if meta_path.exists():
                with open(meta_path, "r", encoding="utf-8") as f:
                    m_data = json.load(f)
                    mbid = str(m_data.get("buildid", "")).strip()
                    if mbid and mbid.isdigit() and mbid != "0":
                        dialog.game_data["buildid"] = mbid
                        return mbid
        except Exception as e:
            logger.debug(f"[GameDetails] Could not read the build id from the manifest metadata: {e}")

    if bid and bid.lower() not in ("unknown", "none", "0", ""):
        return bid

    return ""


from ui.dialogs.game_details.tools_tab import update_depot_label


def configure_depots_wrapper(dialog) -> None:
    parent = getattr(dialog, "parent_window", None)
    if parent and hasattr(parent, "_configure_depots"):
        parent._configure_depots(dialog.game_data)
    update_depot_label(dialog)


def reset_depots_wrapper(dialog) -> None:
    parent = getattr(dialog, "parent_window", None)
    if parent and hasattr(parent, "_reset_depot_selection"):
        parent._reset_depot_selection(dialog.game_data)
    update_depot_label(dialog)


def _atom_move_summary(game_name: str, res: dict) -> str:
    """The message shown after a successful move to AT0-M."""
    depots = res.get("depots_count", 0)
    keys = res.get("keys_count", 0)
    lines = [
        f"'{game_name}' is now an AT0-M game.",
        "",
        f"Added {depots} depot{'s' if depots != 1 else ''} and {keys} decryption key{'s' if keys != 1 else ''} "
        "to SLSsteam's config.",
    ]
    excluded = res.get("excluded_depots") or []
    if excluded:
        lines += [
            "",
            f"Left out {len(excluded)} depot{'s' if len(excluded) != 1 else ''} with no decryption key "
            f"(Hubcap has none yet): {', '.join(str(d) for d in excluded)}. "
            "Steam cannot download them without a key; add them from the Depots tab once Hubcap has one.",
        ]
    if res.get("marker_retained"):
        lines += ["", f"Note: {res.get('marker_retained_reason') or 'the ASSella marker was kept for a retry.'}"]
    lines += [
        "",
        "Next: restart Steam. It verifies the existing files and adds the game to your library.",
        "To use a beta branch, pick it afterwards in the game's Properties in Steam.",
    ]
    return "\n".join(lines)


def _run_atom_move_with_progress(dialog, game_data: dict, game_name: str) -> dict:
    """Run migrate_game_to_atom off the GUI thread behind the progress card."""
    from PyQt6.QtCore import QEventLoop, QThread, pyqtSignal

    from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
    from utils.plugin_games import migrate_game_to_atom

    class _MoveWorker(QThread):
        done = pyqtSignal(dict)

        def run(self):
            try:
                res = migrate_game_to_atom(
                    game_data, settings=dialog.settings, auto_revert_goldberg=True, auto_revert_eos=True
                )
            except Exception as e:  # never leave the card up
                logger.exception(f"[AtomMove] Move of {game_name} crashed")
                res = {"success": False, "error": str(e)}
            self.done.emit(res)

    progress = ThemedProgressDialog(f"Moving {game_name} to AT0-M...", None, 0, 0, dialog)
    worker = _MoveWorker(dialog)
    loop = QEventLoop()
    result: dict = {}

    def _finished(res: dict) -> None:
        result.update(res)
        loop.quit()

    worker.done.connect(_finished)
    progress.show()
    worker.start()
    loop.exec()
    worker.wait()
    if not sip.isdeleted(progress):
        progress.close()
    worker.deleteLater()
    return result


def on_move_to_vapor_clicked(dialog) -> None:
    if not _require_managed_tier(dialog, "move to AT0-M"):
        return

    game_data = dialog.game_data
    appid = str(dialog.appid)
    game_name = game_data.get("game_name") or f"App {appid}"

    # Verify plugins are present before converting to AT0-M
    from utils.plugin_manager import are_plugins_present, is_plugin_check_bypassed
    if not are_plugins_present():
        action = ThemedMessageBox.choices(
            dialog,
            "AT0-M Plugins Required",
            "AT0-M mode requires SLSsteam plugins (download interceptor and Styx).\n\n"
            "The plugins were not found in your SLSsteam plugins directory.",
            [("Open AT0-M Settings", "settings"), ("Cancel", "cancel")],
            default="cancel",
            severity="warning",
            informative="Please go to Settings -> AT0-M and enable/deploy plugin support "
            "(or enable 'I'm using custom plugins (Advanced)') before moving games to AT0-M.",
        )
        if action == "settings":
            parent = getattr(dialog, "parent_window", None)
            while parent and not hasattr(parent, "open_settings") and hasattr(parent, "parent"):
                parent = parent.parent()
            if parent and hasattr(parent, "open_settings"):
                parent.open_settings(initial_tab="at0-m")
            else:
                try:
                    from ui.dialogs.settings import SettingsDialog
                    SettingsDialog(dialog, initial_tab="at0-m").exec()
                except Exception as e:
                    logger.error(f"Error opening settings dialog: {e}")
        return

    if is_plugin_check_bypassed() and not are_plugins_present(ignore_bypass=True):
        warn_box = ThemedMessageBox.warning(
            dialog,
            "Custom Plugins Active",
            "Custom plugins mode is active. Third-party plugin support and compatibility cannot be guaranteed.\n\n"
            "Do you want to proceed with converting to AT0-M?",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        )
        if warn_box != ThemedMessageBox.StandardButton.Yes:
            return

    # Check for AT0-M readiness and complications before moving
    from utils.atom_migration_plan import MigrationSource, build_migration_plan
    from utils.plugin_games import can_use_atom_mode, migrate_game_to_atom

    can_atom, atom_err = can_use_atom_mode(auto_seed=False)
    if not can_atom and "section" in atom_err:
        # Only the AdditionalDepots / DecryptionKeys sections are missing: offer to add them.
        fix = ThemedMessageBox.question(
            dialog,
            "SLSsteam Config Needs Sections",
            f"{atom_err}.\n\nAdd the missing AdditionalDepots and DecryptionKeys sections to config.yaml now?",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.Yes,
        )
        if fix != ThemedMessageBox.StandardButton.Yes:
            return
        can_atom, atom_err = can_use_atom_mode(auto_seed=True)
    if not can_atom:
        ThemedMessageBox.warning(
            dialog,
            "AT0-M Setup Incomplete",
            f"Cannot move to AT0-M mode:\n\n{atom_err}\n\nPlease check your AT0-M and SLSsteam configuration in Settings.",
        )
        return

    plan = build_migration_plan(
        [game_data],
        source=MigrationSource.GAME_DETAILS,
        settings=dialog.settings,
    )
    if not plan.eligible_games:
        reason = plan.skipped_games[0][1] if plan.skipped_games else "Unknown reason"
        ThemedMessageBox.warning(
            dialog,
            "Cannot Move to AT0-M",
            f"'{game_name}' cannot be moved to AT0-M mode:\n\n{reason}",
        )
        return
    game_data = plan.eligible_games[0]
    complications = plan.complications_for(game_data)
    if complications.get("has_complications"):
        from ui.dialogs.atom_complications_dialog import AtomMigrationComplicationsDialog
        from PyQt6.QtWidgets import QDialog

        comp_dlg = AtomMigrationComplicationsDialog(dialog, game_name, appid, complications)
        if comp_dlg.exec() != QDialog.DialogCode.Accepted:
            return
    else:
        reply = ThemedMessageBox.question(
            dialog,
            "Move to AT0-M",
            f"Move '{game_name}' to AT0-M (Steam Native)?\n\n"
            "• Its depots and decryption keys are added to SLSsteam's config.yaml.\n"
            "• The .DepotDownloader folder in the install is removed.\n"
            "• Steam handles updates for it from now on, instead of ASSella.\n\n"
            "Steam is told to verify the existing files after a restart; nothing is downloaded again.",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        )
        if reply != ThemedMessageBox.StandardButton.Yes:
            return

    res = _run_atom_move_with_progress(dialog, game_data, game_name)
    if sip.isdeleted(dialog):
        return

    if not res.get("success"):
        ThemedMessageBox.critical(
            dialog,
            "Move Failed",
            f"'{game_name}' was not moved to AT0-M.\n\n"
            f"{res.get('error', 'Unknown error')}\n\n"
            "It is still an ASSella install. See the log for details.",
        )
        return

    # Update in-memory game_data
    game_data["is_vapor"] = True
    game_data["is_atom"] = True
    game_data["is_plugin_game"] = True
    game_data["source"] = "at0-m"
    game_data["update_status"] = "at0m"

    ThemedMessageBox.information(dialog, "Moved to AT0-M", _atom_move_summary(game_name, res))

    # Close dialog and refresh parent
    if not sip.isdeleted(dialog):
        dialog.accept()
    parent = getattr(dialog, "parent_window", None)
    if parent:
        gm = getattr(parent, "game_manager", None)
        if gm:
            g = gm.get_game(appid)
            if g:
                g["is_vapor"] = True
                g["is_atom"] = True
                g["is_plugin_game"] = True
                g["source"] = "at0-m"
                g["update_status"] = "at0m"
        if hasattr(parent, "_refresh_game_list"):
            parent._refresh_game_list()
        elif hasattr(parent, "refresh_games_list"):
            parent.refresh_games_list()
        elif hasattr(parent, "refresh_library"):
            parent.refresh_library()
        elif hasattr(parent, "_refresh_library"):
            parent._refresh_library()


def on_remove_from_vapor_clicked(dialog) -> None:
    if not _require_managed_tier(dialog, "move back to ASSella"):
        return

    game_data = dialog.game_data
    appid = str(dialog.appid)
    game_name = game_data.get("game_name") or f"App {appid}"

    reply = ThemedMessageBox.question(
        dialog,
        "Move to ASSella",
        f"Move '{game_name}' from AT0-M to ASSella Managed?\n\n"
        "• Unlinks depots and decryption keys from SLSsteam config\n"
        "• Marks the install as ASSella-managed (.DepotDownloader)\n"
        "• Prompts for depot selection and verifies game files\n\n"
        "Do you want to proceed?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if reply != ThemedMessageBox.StandardButton.Yes:
        return

    from utils.plugin_games import convert_plugin_game_to_accela

    # 1. Unregister from AT0-M plugin mode and clean config.yaml (keeps game in AdditionalApps!)
    convert_plugin_game_to_accela(appid)

    # 2. Mark the install as ASSella-managed via .DepotDownloader (the sole
    # marker; no .ACCELA/.assella folders are created anymore). Drop any
    # legacy markers so detection is unambiguous going forward.
    install_path = game_data.get("install_path")
    if install_path and os.path.isdir(install_path):
        import json as _json
        import shutil as _shutil
        import time as _time
        for _legacy in (".ACCELA", ".accela", ".ASSELLA", ".assella"):
            try:
                _lp = os.path.join(install_path, _legacy)
                if os.path.isdir(_lp) and not os.path.islink(_lp):
                    _shutil.rmtree(_lp, ignore_errors=True)
                elif os.path.isfile(_lp) or os.path.islink(_lp):
                    os.remove(_lp)
            except Exception as _e:
                logger.debug(f"[AtomTransition] Legacy marker cleanup failed: {_e}")
        try:
            _ddm = os.path.join(install_path, ".DepotDownloader")
            os.makedirs(_ddm, exist_ok=True)
            _meta = os.path.join(_ddm, "metadata.json")
            if not os.path.exists(_meta):
                with open(_meta, "w", encoding="utf-8") as _mf:
                    _json.dump({
                        "appid": str(appid),
                        "game_name": game_name,
                        "buildid": str(game_data.get("buildid") or ""),
                        "last_updated": int(_time.time()),
                    }, _mf, indent=4)
            logger.info(f"[AtomTransition] Marked {install_path} as ASSella-managed (.DepotDownloader)")
        except Exception as e:
            logger.error(f"[AtomTransition] Failed to mark install as managed: {e}")

    # 3. Update settings & game data
    if dialog.settings:
        dialog.settings.setValue(f"exclude_from_update_all/{appid}", False)

    game_data["is_vapor"] = False
    game_data["is_atom"] = False
    game_data["is_plugin_game"] = False
    game_data["source"] = "ACCELA"
    game_data["update_status"] = "up_to_date"

    # 4. Trigger verification of game files (this will cleanly present DepotSelectionDialog once)
    parent = getattr(dialog, "parent_window", None)
    if parent and hasattr(parent, "_fetch_game_manifest"):
        try:
            parent._fetch_game_manifest(dict(game_data, _is_verify=True), is_verify=True)
        except Exception as e:
            logger.warning(f"[AtomTransition] Could not trigger manifest verification: {e}")

    ThemedMessageBox.information(
        dialog,
        "Moved to ASSella",
        f"'{game_name}' is now managed by ASSella.\n"
        "SLSsteam config has been updated and the game files will be verified.",
    )

    # 7. Close dialog and refresh parent
    if not sip.isdeleted(dialog):
        dialog.accept()
    if parent:
        gm = getattr(parent, "game_manager", None)
        if gm:
            g = gm.get_game(appid)
            if g:
                g["is_vapor"] = False
                g["is_atom"] = False
                g["is_plugin_game"] = False
                g["source"] = "ACCELA"
                g["update_status"] = "up_to_date"
        if hasattr(parent, "_refresh_game_list"):
            parent._refresh_game_list()
        elif hasattr(parent, "refresh_games_list"):
            parent.refresh_games_list()
        elif hasattr(parent, "refresh_library"):
            parent.refresh_library()
        elif hasattr(parent, "_refresh_library"):
            parent._refresh_library()


# Atom aliases
on_move_to_atom_clicked = on_move_to_vapor_clicked
on_remove_from_atom_clicked = on_remove_from_vapor_clicked
