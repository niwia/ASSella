import logging
import sys

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSlider,
    QComboBox,
)
from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.widgets.modern_dropdown import ModernComboBox
from ui.sizes import size_control

from utils.color_utils import get_raised_surface_tokens
from utils.helpers import create_checkbox_setting
from utils.yaml_config_manager import is_slssteam_mode_enabled

logger = logging.getLogger(__name__)


def _workshop_slider_style(color: str) -> str:
    return """
        QSlider::groove:horizontal {
            border: none;
            height: 6px;
            background: rgba(255, 255, 255, 0.1);
            border-radius: 3px;
        }
        QSlider::sub-page:horizontal {
            background: %s;
            border-radius: 3px;
        }
        QSlider::handle:horizontal {
            background: %s;
            border: none;
            width: 16px;
            height: 16px;
            margin: -5px 0;
            border-radius: 8px;
        }
        QSlider::handle:horizontal:hover {
            background: white;
        }
    """ % (color, color)


_WORKSHOP_MAX_TOOLTIP_DDM = (
    "DepotDownloaderMod workshop downloads only: exactly this fixed number "
    "of concurrent workshop downloads is used. Applies to the next "
    "workshop download."
)
_WORKSHOP_MAX_TOOLTIP_OMEGA = (
    "Not used by omega_factor: workshop downloads use the global Omega "
    "download speed limit (Settings -> Downloads -> Download Speed "
    "Limit), so no separate workshop cap is needed. This fixed count "
    "applies only to DepotDownloaderMod. Your saved value is kept "
    "unchanged. Applies to the next workshop download."
)
_WORKSHOP_MAX_TOOLTIP_OFF = "Enable the workshop downloader to change this fixed count."
_WORKSHOP_MAX_HINT_DDM = (
    "DepotDownloaderMod only: exactly this fixed count is used for "
    "workshop downloads. Applies to the next workshop download."
)
_WORKSHOP_MAX_HINT_OMEGA = (
    "omega_factor selected: workshop downloads use the global Omega "
    "speed limit (Downloads tab) — no separate workshop cap needed. "
    "This fixed count is kept unchanged."
)
_WORKSHOP_MAX_HINT_OFF = "Workshop downloader is off."


def _ws_alive_widget(dialog, name: str):
    """Return ``dialog.<name>`` if it exists and its C++ widget is not deleted."""
    widget = getattr(dialog, name, None)
    if widget is None:
        return None
    try:
        from PyQt6 import sip

        if sip.isdeleted(widget):
            return None
    except Exception as err:
        logger.debug("[settings] could not check widget %s liveness: %s", name, err)
    return widget


def refresh_workshop_policy_controls(dialog) -> None:
    """Sync the workshop concurrency slider with workshop + engine state.

    The fixed workshop count (``workshop_max_downloads``) is a
    DepotDownloaderMod-only control, shown/enabled only when the workshop
    downloader itself is on.  With omega_factor selected, workshop
    downloads use the global Omega speed limit from the Downloads tab
    instead, so this slider is disabled/greyed with that explanation and
    no duplicate workshop cap is offered.  Disabled controls keep their
    values, so switching engines never overwrites the saved count.

    Safe to call when the Advanced page has not been built yet or its
    widgets have been destroyed (lazy Settings pages): missing/deleted
    widgets are skipped.
    """
    try:
        from core.download_engine import ENGINE_OMEGA, get_selected_download_engine

        is_omega = get_selected_download_engine(getattr(dialog, "settings", None)) == ENGINE_OMEGA
    except Exception as err:
        logger.debug("[settings] could not read download engine, assuming omega_factor: %s", err)
        is_omega = True

    enable_cb = _ws_alive_widget(dialog, "enable_workshop_downloader_checkbox")
    if enable_cb is not None:
        try:
            workshop_on = bool(enable_cb.isChecked())
        except (RuntimeError, AttributeError) as err:
            logger.debug("[settings] could not read workshop toggle: %s", err)
            workshop_on = False
    else:
        try:
            workshop_on = bool(
                dialog.settings.value("enable_workshop_downloader", False, type=bool)
            )
        except Exception as err:
            logger.debug("[settings] could not read workshop preference: %s", err)
            workshop_on = False

    effective = workshop_on and not is_omega
    if is_omega:
        tooltip = _WORKSHOP_MAX_TOOLTIP_OMEGA
        hint_text = _WORKSHOP_MAX_HINT_OMEGA
    elif workshop_on:
        tooltip = _WORKSHOP_MAX_TOOLTIP_DDM
        hint_text = _WORKSHOP_MAX_HINT_DDM
    else:
        tooltip = _WORKSHOP_MAX_TOOLTIP_OFF
        hint_text = _WORKSHOP_MAX_HINT_OFF

    accent = str(getattr(dialog, "accent_color", "") or "#C06C84")
    grey = "rgba(255, 255, 255, 0.28)"
    try:
        bg = dialog.settings.value("background_color", "#111318", type=str) or "#111318"
    except Exception:
        bg = "#111318"
    tokens = get_raised_surface_tokens(bg)

    # Steam integration / cell id stay governed by the workshop toggle
    # alone (they apply under either engine); only the fixed-count
    # slider is engine-gated.
    steam_cb = _ws_alive_widget(dialog, "workshop_steam_checkbox")
    if steam_cb is not None:
        steam_cb.setEnabled(workshop_on)
    cell_input = _ws_alive_widget(dialog, "workshop_cell_id_input")
    if cell_input is not None:
        cell_input.setEnabled(workshop_on)
    cell_label = _ws_alive_widget(dialog, "workshop_cell_id_label")
    if cell_label is not None:
        color = tokens["ink"] if workshop_on else tokens["ink_disabled"]
        cell_label.setStyleSheet(f"color: {color}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")

    slider = _ws_alive_widget(dialog, "workshop_max_dl_slider")
    if slider is not None:
        slider.setEnabled(effective)
        slider.setStyleSheet(_workshop_slider_style(accent if effective else grey))
        slider.setToolTip(tooltip)
    value_lbl = _ws_alive_widget(dialog, "workshop_max_dl_val_lbl")
    if value_lbl is not None:
        value_lbl.setEnabled(effective)
        value_color = tokens["ink_faint"] if effective else tokens["ink_subtle"]
        value_lbl.setStyleSheet(f"color: {value_color}; font-size: 9pt; font-weight: bold; border: none; background: transparent;")
    max_label = _ws_alive_widget(dialog, "workshop_max_dl_label")
    if max_label is not None:
        max_label.setText(
            "Max Concurrent Workshop Downloads (DDM only):"
            if is_omega
            else "Max Concurrent Workshop Downloads:"
        )
        color = tokens["ink"] if effective else tokens["ink_disabled"]
        max_label.setStyleSheet(f"color: {color}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
        max_label.setToolTip(tooltip)
    hint = _ws_alive_widget(dialog, "workshop_max_dl_hint_lbl")
    if hint is not None:
        hint.setText(hint_text)
        hint.setToolTip(tooltip)
        hint.setStyleSheet("color: rgba(255, 255, 255, 0.55); font-size: 8.5pt; border: none; background: transparent;")


def refresh_download_engine_note(dialog) -> None:
    """Refresh the Advanced engine status note for the current selection.

    Distinguishes the missing-worker cases honestly: with **no** speed
    limit configured, downloads fall back to DepotDownloaderMod; with a
    cap configured (> 0), that fallback would silently run unlimited, so
    launches are **refused** instead until the worker is built, the cap
    is removed, or DepotDownloaderMod is explicitly selected.  Safe to
    call when the note widget does not exist (Advanced unbuilt/deleted).
    """
    note = _ws_alive_widget(dialog, "download_engine_status_note")
    if note is None:
        return
    settings = getattr(dialog, "settings", None)
    try:
        from core.download_engine import (
            ENGINE_DDM,
            ENGINE_OMEGA,
            find_omega_binary,
            get_selected_download_engine,
        )
        from utils.settings import (
            DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB,
            download_speed_slider_tick_to_mbps,
            get_download_speed_effective_range_max_mbps,
            get_download_speed_limit_bps,
        )

        # Prefer the live pending value when the Downloads page exists:
        # slider changes are only persisted to settings on dialog save,
        # so the pending scalar is the truth while Settings stays open.
        # Ticks are display-only -- an exact cap can sit below one tick
        # (0.015 MB/s at a 1000 MB/s range renders at tick 1, which as a
        # tick value would mean 1 MB/s, yet the exact cap is still
        # 15_000 bps) -- so read the pending scalar first
        # and convert tick -> fractional MB/s -> bps only as a fallback
        # (tick 1 at a 15 MB/s range is a real 15_000 bps cap, not the
        # 1_000_000 bps the old integer-MB/s reading produced).
        cap_bps = None
        live_slider = _ws_alive_widget(dialog, "download_speed_limit_slider")
        if live_slider is not None:
            try:
                pending_mbps = getattr(dialog, "_download_speed_limit_pending_mbps", None)
                if pending_mbps is not None:
                    cap_bps = int(round(float(pending_mbps) * DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB))
                else:
                    range_max_mbps = getattr(dialog, "_download_speed_limit_range_mbps", None)
                    if range_max_mbps is None:
                        range_max_mbps = get_download_speed_effective_range_max_mbps(settings)
                    cap_bps = int(
                        round(
                            download_speed_slider_tick_to_mbps(live_slider.value(), range_max_mbps)
                            * DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB
                        )
                    )
            except (RuntimeError, TypeError, ValueError, OverflowError):
                cap_bps = None
        if cap_bps is None:
            cap_bps = get_download_speed_limit_bps(settings)
        capped = cap_bps > 0
        # Track only capped-ness so the live cap-sync refreshes on flips:
        # the warning text below is threshold-only (it intentionally does
        # not state the exact limit), so non-zero changes (e.g. 5 -> 20
        # MB/s) need neither a refresh nor a fresh binary probe.
        dialog._engine_note_last_capped = capped
        combo = _ws_alive_widget(dialog, "download_engine_combo")
        sel = None
        if combo is not None:
            try:
                sel = combo.currentData()
            except (RuntimeError, AttributeError):
                sel = None
        if sel is None:
            sel = get_selected_download_engine(settings)
        if sel == ENGINE_DDM:
            note.setText("Active engine: DepotDownloaderMod (Legacy .NET runtime).")
            return
        if sel != ENGINE_OMEGA:
            note.setText("Active engine: DepotDownloaderMod (Legacy .NET runtime).")
            return
        omega_bin = find_omega_binary()
        if omega_bin:
            note.setText(f"Active engine: omega_factor ({omega_bin}).")
        elif capped:
            note.setText(
                "omega_factor binary not found in deps/ or PATH, and a "
                "download speed limit is configured — "
                "downloads will be refused instead of falling back to "
                "DepotDownloaderMod (Legacy .NET), which has no "
                "speed-limit support and would run unlimited. Build the "
                "worker (scripts/build-omega.sh), set the speed limit to "
                "Unlimited in the Downloads tab, or explicitly switch "
                "to DepotDownloaderMod."
            )
        else:
            note.setText(
                "omega_factor binary not found in deps/ or PATH — downloads will automatically "
                "fall back to DepotDownloaderMod (Legacy .NET) until built (scripts/build-omega.sh). "
                "No speed limit is configured."
            )
    except Exception as err:
        logger.debug("[settings] could not refresh engine note: %s", err)


def install_download_engine_note_cap_sync(dialog) -> None:
    """Connect Downloads-tab cap flips to the Advanced engine note, once.

    The speed-limit slider lives on the Downloads page while the
    missing-worker note lives on Advanced; when both exist in the same
    Settings dialog, capped<->unlimited flips refresh the note live.
    The connection is installed at most once per (dialog, slider) pair
    and the handler is kept on the dialog, so repeated calls never stack
    duplicate connections and nothing outlives the dialog/slider.
    """
    slider = _ws_alive_widget(dialog, "download_speed_limit_slider")
    note = _ws_alive_widget(dialog, "download_engine_status_note")
    if slider is None or note is None:
        return
    if getattr(dialog, "_engine_note_cap_slider", None) is slider:
        return
    try:
        # Seed from the authoritative pending scalar when the Downloads
        # page set one (an exact sub-tick cap renders at tick 1 yet is
        # still capped at its exact value); fall back to the tick
        # otherwise.
        pending_mbps = getattr(dialog, "_download_speed_limit_pending_mbps", None)
        dialog._engine_note_last_capped = (
            float(pending_mbps) > 0 if pending_mbps is not None else int(slider.value()) > 0
        )
    except (RuntimeError, TypeError, ValueError, OverflowError) as err:
        logger.debug("[settings] could not seed engine-note cap state: %s", err)
        dialog._engine_note_last_capped = None

    def _on_cap_changed(value):
        # The pending scalar is authoritative while Settings is open (it
        # is only persisted to settings on save, and the Downloads-page
        # handler updates it on genuine slider moves before this runs).
        # ``value`` is a tick in 0..1000 over the display range, so any
        # tick > 0 is a fractional cap > 0 -- the old integer-MB/s
        # truncation must not be revived.
        try:
            pending_mbps = getattr(dialog, "_download_speed_limit_pending_mbps", None)
            capped = float(pending_mbps) > 0 if pending_mbps is not None else int(value) > 0
        except (TypeError, ValueError, OverflowError) as err:
            logger.debug("[settings] engine-note cap sync: ignored %s", err)
            return
        if capped == getattr(dialog, "_engine_note_last_capped", None):
            return
        dialog._engine_note_last_capped = capped
        refresh_download_engine_note(dialog)

    slider.valueChanged.connect(_on_cap_changed)
    dialog._engine_note_cap_slider = slider
    dialog._engine_note_cap_handler = _on_cap_changed


def create_advanced_tab(dialog) -> QWidget:
    """Create the Advanced settings tab with specialized settings."""
    tab = QWidget()
    tab.setStyleSheet("background: transparent;")
    layout = QVBoxLayout(tab)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(8)

    dialog.auto_skip_single_choice_checkbox = None
    dialog.probe_cdn_checkbox = None
    if dialog.settings.value("probe_cdn") is None:
        dialog.settings.setValue("probe_cdn", True)
    if dialog.settings.value("auto_skip_single_choice") is None:
        dialog.settings.setValue("auto_skip_single_choice", True)

    # Advanced Download Settings Card (Modular Engine Selector)
    from core.download_engine import (
        DOWNLOAD_ENGINE_OPTIONS,
        get_selected_download_engine,
        set_selected_download_engine,
    )

    eng_card, eng_layout = dialog._create_card_frame("Advanced Download Settings")
    eng_row = QHBoxLayout()
    eng_row.setContentsMargins(2, 2, 2, 2)
    eng_row.setSpacing(10)

    eng_label = QLabel("Download Engine:")
    eng_label.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    eng_label.setToolTip(
        "omega_factor is ASSella's default native Rust engine (faster resume, honest wire speed, cooperative pause). "
        "Switch to DepotDownloaderMod (.NET) if troubleshooting a legacy edge case."
    )
    eng_row.addWidget(eng_label, 1)

    dialog.download_engine_combo = ModernComboBox()
    dialog.download_engine_combo.setCursor(Qt.CursorShape.PointingHandCursor)
    for label, key in DOWNLOAD_ENGINE_OPTIONS:
        dialog.download_engine_combo.addItem(label, key)

    cur_engine = get_selected_download_engine(dialog.settings)
    cur_idx = dialog.download_engine_combo.findData(cur_engine)
    dialog.download_engine_combo.setCurrentIndex(cur_idx if cur_idx >= 0 else 0)
    size_control(dialog.download_engine_combo, "lg")
    eng_row.addWidget(dialog.download_engine_combo)
    eng_layout.addLayout(eng_row)

    status_note = QLabel()
    status_note.setWordWrap(True)
    status_note.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 8.5pt; border: none; background: transparent;")
    dialog.download_engine_status_note = status_note

    def _refresh_engine_note():
        refresh_download_engine_note(dialog)

    def _on_engine_changed(_idx):
        set_selected_download_engine(
            dialog.settings, dialog.download_engine_combo.currentData()
        )
        _refresh_engine_note()
        # Keep the Downloads tab's engine-specific controls (DDM-only fixed
        # concurrency, Omega-only speed limit) in sync while Settings stays
        # open. When Downloads has never been built this is a no-op and its
        # lazy page is not forced into existence; when its widgets are gone,
        # the refresh helper skips them safely.
        if (
            getattr(dialog, "max_downloads_slider", None) is not None
            or getattr(dialog, "download_speed_limit_slider", None) is not None
        ):
            try:
                from ui.dialogs.settings_tabs.downloads_tab import (
                    refresh_download_policy_controls,
                )

                refresh_download_policy_controls(dialog)
            except Exception as _silent_err:
                logger.debug(
                    "[settings] engine change: ignored %s", _silent_err, exc_info=False
                )
        # The workshop fixed count is DepotDownloaderMod-only too: with
        # omega_factor selected, workshop downloads use the global Omega
        # speed limit, so re-sync the workshop slider live as well.
        try:
            refresh_workshop_policy_controls(dialog)
        except Exception as _silent_err:
            logger.debug(
                "[settings] engine change: ignored %s", _silent_err, exc_info=False
            )

    dialog.download_engine_combo.currentIndexChanged.connect(_on_engine_changed)
    _refresh_engine_note()
    # If the Downloads page (and its speed slider) already exists, hook
    # capped<->unlimited flips into the note above. No-op when Downloads
    # is unbuilt; the Downloads builder installs the same guarded
    # connection when it is created later.
    install_download_engine_note_cap_sync(dialog)
    eng_layout.addWidget(status_note)
    layout.addWidget(eng_card)

    # Workshop Downloader Settings Card
    ws_card, ws_layout = dialog._create_card_frame("Workshop settings (deprecated)")

    dialog.enable_workshop_downloader_checkbox = create_checkbox_setting(
        "Enable workshop downloader",
        "enable_workshop_downloader",
        False,
        dialog,
        "Enable legacy Steam Workshop downloader. Deprecated feature.",
        show_description=False,
    )
    ws_layout.addWidget(dialog.enable_workshop_downloader_checkbox)

    dialog.workshop_steam_checkbox = create_checkbox_setting(
        "Enable Steam Integration for Workshop Downloads",
        "workshop_steam_enabled",
        True,
        dialog,
        "Directs workshop downloads to your detected Steam library directories.",
        show_description=False,
    )
    ws_layout.addWidget(dialog.workshop_steam_checkbox)

    ws_grid = QGridLayout()
    ws_grid.setContentsMargins(4, 4, 4, 4)
    ws_grid.setSpacing(12)
    ws_grid.setColumnStretch(0, 0)
    ws_grid.setColumnStretch(1, 1)

    ws_max_dl_label = QLabel("Max Concurrent Workshop Downloads:")
    ws_max_dl_label.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    ws_max_dl_label.setToolTip(_WORKSHOP_MAX_TOOLTIP_DDM)
    dialog.workshop_max_dl_label = ws_max_dl_label

    dialog.workshop_max_dl_slider = QSlider(Qt.Orientation.Horizontal)
    dialog.workshop_max_dl_slider.setRange(1, 30)
    dialog.workshop_max_dl_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
    dialog.workshop_max_dl_slider.setTickInterval(1)
    dialog.workshop_max_dl_slider.setStyleSheet(_workshop_slider_style(dialog.accent_color))
    dialog.workshop_max_dl_slider.setToolTip(_WORKSHOP_MAX_TOOLTIP_DDM)

    from utils.settings import normalize_max_downloads

    current_ws_max = normalize_max_downloads(
        dialog.settings.value("workshop_max_downloads", 8)
    )
    dialog.workshop_max_dl_slider.setValue(current_ws_max)

    dialog.workshop_max_dl_val_lbl = QLabel(str(dialog.workshop_max_dl_slider.value()))
    dialog.workshop_max_dl_val_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.8); font-size: 9pt; font-weight: bold; border: none; background: transparent;")
    dialog.workshop_max_dl_val_lbl.setFixedWidth(30)
    dialog.workshop_max_dl_slider.valueChanged.connect(lambda val: dialog.workshop_max_dl_val_lbl.setText(str(val)))

    ws_slider_layout = QHBoxLayout()
    ws_slider_layout.addWidget(dialog.workshop_max_dl_slider, 1)
    ws_slider_layout.addWidget(dialog.workshop_max_dl_val_lbl)

    ws_grid.addWidget(ws_max_dl_label, 0, 0)
    ws_grid.addLayout(ws_slider_layout, 0, 1)

    ws_cell_id_label = QLabel("Cell ID:")
    ws_cell_id_label.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    dialog.workshop_cell_id_label = ws_cell_id_label
    dialog.workshop_cell_id_input = QLineEdit()
    dialog.workshop_cell_id_input.setPlaceholderText("Optional")
    dialog.workshop_cell_id_input.setText(dialog.settings.value("workshop_cell_id", "", type=str))
    dialog.workshop_cell_id_input.setFixedWidth(160)

    ws_cell_layout = QHBoxLayout()
    ws_cell_layout.addWidget(dialog.workshop_cell_id_input)
    ws_cell_layout.addStretch(1)

    ws_grid.addWidget(ws_cell_id_label, 1, 0)
    ws_grid.addLayout(ws_cell_layout, 1, 1)

    ws_layout.addLayout(ws_grid)

    # Explains the engine gating of the fixed workshop count (DDM only);
    # under omega_factor, workshop downloads use the global Omega speed
    # limit instead of a duplicate cap here.
    dialog.workshop_max_dl_hint_lbl = QLabel(_WORKSHOP_MAX_HINT_DDM)
    dialog.workshop_max_dl_hint_lbl.setWordWrap(True)
    dialog.workshop_max_dl_hint_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.55); font-size: 8.5pt; border: none; background: transparent;")
    ws_layout.addWidget(dialog.workshop_max_dl_hint_lbl)

    def _on_workshop_enabled_toggled(checked: bool):
        if checked:
            reply = ThemedMessageBox.question(
                dialog,
                "Workshop downloader is retired",
                "The Workshop downloader no longer works reliably.\n\n"
                "AT0-M gives you Workshop mods now: subscribe to a mod in Steam and "
                "Steam downloads and updates it for you.\n\n"
                "Turn the old downloader on anyway?",
                ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                ThemedMessageBox.StandardButton.No,
            )
            if reply != ThemedMessageBox.StandardButton.Yes:
                dialog.enable_workshop_downloader_checkbox.blockSignals(True)
                dialog.enable_workshop_downloader_checkbox.setChecked(False)
                dialog.enable_workshop_downloader_checkbox.blockSignals(False)
                dialog.settings.setValue("enable_workshop_downloader", False)
                refresh_workshop_policy_controls(dialog)
                return
        dialog.settings.setValue("enable_workshop_downloader", checked)
        refresh_workshop_policy_controls(dialog)

    dialog.enable_workshop_downloader_checkbox.toggled.connect(_on_workshop_enabled_toggled)

    # Apply initial disabled/enabled state based on settings
    from core.manifest_provider import active_provider_supports
    from core.providers import Capability

    if not active_provider_supports(Capability.WORKSHOP, settings=dialog.settings):
        dialog.enable_workshop_downloader_checkbox.blockSignals(True)
        dialog.enable_workshop_downloader_checkbox.setChecked(False)
        dialog.enable_workshop_downloader_checkbox.blockSignals(False)
        dialog.enable_workshop_downloader_checkbox.setEnabled(False)
        dialog.enable_workshop_downloader_checkbox.setToolTip(
            "Workshop Downloader is disabled when the primary provider does not "
            "support Workshop content."
        )
        refresh_workshop_policy_controls(dialog)
    else:
        refresh_workshop_policy_controls(dialog)

    layout.addWidget(ws_card)

    # Post-Processing Card
    pp_card, pp_layout = dialog._create_card_frame("Advanced Post-Processing")
    dialog.achievements_checkbox = create_checkbox_setting(
        "Generate Achievements (Recommended Off)",
        "generate_achievements",
        False,
        dialog,
        "Automatically generate achievement configuration files during post-processing.",
        show_description=False,
    )
    pp_layout.addWidget(dialog.achievements_checkbox)

    dialog.auto_apply_goldberg_checkbox = create_checkbox_setting(
        "Auto-apply Goldberg on Install (Experimental)",
        "auto_apply_goldberg",
        False,
        dialog,
        "Automatically apply Goldberg Steam Emulator after game download finishes.",
        show_description=False,
    )
    pp_layout.addWidget(dialog.auto_apply_goldberg_checkbox)

    dialog.auto_run_steamless_checkbox = create_checkbox_setting(
        "Auto-run Steamless on Install/Update",
        "auto_run_steamless_post_install",
        True,
        dialog,
        "Automatically unpack SteamStub DRM with Steamless after game installation or update finishes.",
        show_description=False,
    )
    pp_layout.addWidget(dialog.auto_run_steamless_checkbox)

    dialog.auto_run_steamless_checkbox.toggled.connect(
        lambda _checked: steamless_unchecked_warning(dialog)
    )

    dialog.rescan_library_checkbox = create_checkbox_setting(
        "Auto-rescan library after downloads finish",
        "rescan_library_after_download",
        True,
        dialog,
        "Automatically scans all Steam libraries and recalculates game sizes after a download completes. Uncheck to save disk I/O.",
        show_description=False,
    )
    pp_layout.addWidget(dialog.rescan_library_checkbox)

    layout.addWidget(pp_card)
    layout.addStretch()

    dialog.tab_widget.addTab(tab, "Advanced")
    return tab


def steamless_unchecked_warning(dialog) -> None:
    """Run humorous 4-stage confirmation gauntlet when user unchecks Auto-run Steamless."""
    checkbox = getattr(dialog, "auto_run_steamless_checkbox", None)
    if not checkbox:
        return
    if checkbox.isChecked():
        dialog.settings.setValue("auto_run_steamless_post_install", True)
        dialog.settings.sync()
        return

    # User is attempting to turn it OFF.
    def _cancel():
        checkbox.blockSignals(True)
        checkbox.setChecked(True)
        checkbox.blockSignals(False)
        dialog.settings.setValue("auto_run_steamless_post_install", True)
        dialog.settings.sync()

    # Stage 1: Are you sure?
    r1 = ThemedMessageBox.warning(
        dialog,
        "Disable Steamless",
        "Are you sure? This is an advanced feature and not recommended to turn off.",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if r1 != ThemedMessageBox.StandardButton.Yes:
        _cancel()
        return

    # Stage 2: Are you really really sure?
    r2 = ThemedMessageBox.warning(
        dialog,
        "Disable Steamless",
        "Are you really really sure?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if r2 != ThemedMessageBox.StandardButton.Yes:
        _cancel()
        return

    # Stage 3: Are you sure?
    r3 = ThemedMessageBox.warning(
        dialog,
        "Disable Steamless",
        "Are you sure?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if r3 != ThemedMessageBox.StandardButton.Yes:
        _cancel()
        return

    # Stage 4: For the last time, are you really sure?
    r4 = ThemedMessageBox.warning(
        dialog,
        "Disable Steamless",
        "For the last time, are you really sure?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if r4 != ThemedMessageBox.StandardButton.Yes:
        _cancel()
        return

    # Survived all 4 "Yes" prompts: safely deactivate
    dialog.settings.setValue("auto_run_steamless_post_install", False)
    dialog.settings.sync()


def goldberg_checked_warning(dialog) -> None:
    """Warn when Goldberg is enabled alongside Steam integration."""
    checkbox = dialog.auto_apply_goldberg_checkbox
    if not checkbox.isChecked():
        return

    integration_enabled = (
        dialog.sls_mode_checkbox.isChecked()
        if dialog.sls_mode_checkbox is not None
        else is_slssteam_mode_enabled()
    )
    if not integration_enabled:
        return

    warning = "You are about to enable Goldberg integration which is meant to be able to play your downloaded games WITHOUT Steam. If you are going to use Steam to play your games keep this disabled, otherwise things will break. You have been warned. Continue?"
    if goldberg_warning_box(dialog, checkbox, warning):
        return


def goldberg_checked_warning_from_mode(dialog, type) -> None:
    """Warn when Steam integration is enabled while Goldberg is active."""
    checkbox = dialog.sls_mode_checkbox
    if not checkbox.isChecked():
        return
    try:
        if not dialog.auto_apply_goldberg_checkbox.isChecked():
            return
    except AttributeError:
        if not dialog.settings.value("auto_apply_goldberg", False):
            return

    warning = f"You are about to enable {type} integration which is meant to be able to play your downloaded games WITH Steam. But you have Goldberg enabled, which is meant to be able to play your games WITHOUT Steam, if you are going to use Steam to play your games disable Goldberg in settings."
    if goldberg_warning_box(dialog, checkbox, warning):
        return


def goldberg_warning_box(dialog, checkbox, warning) -> bool:
    reply = ThemedMessageBox.warning(
        dialog,
        "Warning",
        warning,
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )

    if reply == ThemedMessageBox.StandardButton.No:
        checkbox.setChecked(False)
        checkbox.checkbox.setCheckState(Qt.CheckState.Unchecked)
        return True

    second_reply = ThemedMessageBox.warning(
        dialog,
        "Warning",
        warning + " \n\nAre you sure?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )

    if second_reply == ThemedMessageBox.StandardButton.No:
        checkbox.setChecked(False)
        checkbox.checkbox.setCheckState(Qt.CheckState.Unchecked)
        return True

    return False


def on_experimental_acf_toggled(dialog, state):
    is_checked = (state == Qt.CheckState.Checked.value or state == True or state == 2)

    # 1. prompt_steam_restart is always disabled/off by default
    dialog.settings.setValue("prompt_steam_restart", False)
    if hasattr(dialog, "prompt_steam_restart_checkbox") and dialog.prompt_steam_restart_checkbox is not None:
        dialog.prompt_steam_restart_checkbox.setChecked(False)
        dialog.prompt_steam_restart_checkbox.setLocked(True, "Disabled while 'SLSsteam API' is active.")

    # 2. sls_config_management is linked in lockstep with SLSsteam API
    dialog.settings.setValue("sls_config_management", is_checked)
    if hasattr(dialog, "sls_config_management_checkbox") and dialog.sls_config_management_checkbox is not None:
        dialog.sls_config_management_checkbox.setChecked(is_checked)

    # 3. library_mode_checkbox (Limit Downloads to Steam Libraries)
    if hasattr(dialog, "library_mode_checkbox") and dialog.library_mode_checkbox is not None:
        if is_checked:
            if not hasattr(dialog, "_saved_library_mode_pref"):
                dialog._saved_library_mode_pref = dialog.library_mode_checkbox.isChecked()
            dialog.library_mode_checkbox.setChecked(True)
            dialog.library_mode_checkbox.setLocked(True, "Must be enabled when 'SLSsteam API' is active.")
        else:
            dialog.library_mode_checkbox.setLocked(False)
            if hasattr(dialog, "_saved_library_mode_pref"):
                dialog.library_mode_checkbox.setChecked(dialog._saved_library_mode_pref)


    # 4. Silently ensure SLS prerequisites (API: yes, LogLevels: 0x2) in config.yaml if checked
    if is_checked:
        try:
            from utils.yaml_config_manager import get_user_config_path, ensure_slssteam_prerequisites
            config_path = get_user_config_path()
            if config_path.exists():
                ensure_slssteam_prerequisites(config_path)
        except Exception as e:
            logger.warning(f"Failed to ensure SLS prerequisites in config.yaml: {e}")
