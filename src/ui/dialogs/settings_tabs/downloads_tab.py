import logging
import os
import sys

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QFrame,
    QLabel,
    QComboBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QCheckBox,
    QLineEdit,
    QTabWidget,
    QDialog,
    QScrollArea,
)
from ui.widgets.modern_dropdown import ModernComboBox
from ui.sizes import size_control
from ui.dialogs.themed_file_dialog import ThemedFileDialog
from ui.dialogs.themed_message_box import ThemedMessageBox

from ui.dialogs.settings_tabs.windows_depot_warning import WindowsDepotWarningDialog
from utils.helpers import create_checkbox_setting
from utils.paths import is_valid_download_directory, is_blacklisted_system_path, normalize_to_library_root

logger = logging.getLogger(__name__)


def _scrolled(page: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setStyleSheet("QScrollArea { border: none; background: transparent; }")
    area.setWidget(page)
    return area


def _dialog_surface(dialog) -> tuple[str, str]:
    """(overlay rgb, ink) for the settings surface this tab sits on.

    Same polarity helper as the dialog stylesheet: white overlays/ink on
    dark backgrounds, black on light ones, so tab labels stay readable
    under every theme instead of assuming a dark window.
    """
    from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

    settings = getattr(dialog, "settings", None)
    bg = str(settings.value("background_color", "#141416")) if settings else "#141416"
    return (
        surface_overlay_rgb(bg),
        get_best_foreground_color(bg, dark_color="#121214", light_color="#FFFFFF"),
    )


def _horizontal_slider_style(color: str, track: str | None = None) -> str:
    return """
        QSlider::groove:horizontal {
            border: none;
            height: 6px;
            background: %s;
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
    """ % (track or "rgba(255, 255, 255, 0.1)", color, color)


def _alive_widget(dialog, name: str):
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


# -- Download-policy (engine) control state ---------------------------------
# Concurrency (``max_downloads``) is a DepotDownloaderMod-only, exact fixed
# count.  The speed limit (``download_speed_limit_mbps``) is an
# omega_factor-only cap.  Neither takes effect on a job that is already
# running; both are picked up by the next download job.
_MAX_DL_TOOLTIP_DDM = (
    "DepotDownloaderMod only: downloads use exactly this fixed number of "
    "concurrent chunk downloads. Applies to the next download job, not a "
    "download that is already running."
)
_MAX_DL_TOOLTIP_OMEGA = (
    "Not used by omega_factor: this fixed concurrency applies only to "
    "DepotDownloaderMod (select it under Settings -> Advanced -> Download "
    "Engine). Your saved value is kept unchanged. Applies to the next "
    "download job."
)
_SPEED_TOOLTIP_OMEGA = (
    "omega_factor only: maximum total download speed in MB/s (decimal: "
    "1 MB = 1,000,000 bytes), adjustable in fine fractional steps. "
    "The slider always has 1,000 steps across its current range (see "
    "the range controls below), so at a 15 MB/s range one step is "
    "0.015 MB/s. 0 means Unlimited. Applies to the next download job, "
    "not a download that is already running."
)
_SPEED_RANGE_TOOLTIP_MANUAL = (
    "Manual slider range only: this maximum sizes the slider's display "
    "range in MB/s. It does not cap downloads and does not change your "
    "configured speed limit. When it is below your current limit, the "
    "display range expands to your current limit so that limit stays "
    "reachable. Applies to the next download job."
)
_SPEED_RANGE_TOOLTIP_AUTO = (
    "Auto slider range: the display range follows the fastest sustained "
    "speed observed during ordinary uncapped downloads (default "
    "20 MB/s until one is observed), expanded to include your current "
    "limit when higher. Observed speed reflects Steam CDN/proxy "
    "delivery, not your line capacity; no speed-test traffic is "
    "generated. Applies to the next download job."
)
_SPEED_RANGE_HINT_DDM = (
    "Not supported by DepotDownloaderMod — the slider range is not used "
    "with that engine; your saved limit, manual max, mode and observed "
    "estimate are kept unchanged."
)
_SPEED_TOOLTIP_DDM = (
    "Not supported by DepotDownloaderMod: no speed cap is applied with "
    "that engine. This limit applies only to omega_factor (select it "
    "under Settings -> Advanced -> Download Engine). Your saved value is "
    "kept unchanged. Applies to the next download job."
)
_MAX_DL_HINT_DDM = (
    "DepotDownloaderMod only: exactly this fixed count is used. "
    "Applies to the next download job."
)
_MAX_DL_HINT_OMEGA = (
    "Not used by omega_factor — this fixed count is for "
    "DepotDownloaderMod only; your saved value is kept unchanged."
)
_SPEED_HINT_OMEGA = (
    "omega_factor only. 0 = Unlimited. Applies to the next download job."
)
_SPEED_HINT_DDM = (
    "Not supported by DepotDownloaderMod — no speed cap is applied "
    "with that engine; your saved value is kept unchanged."
)


def _selected_is_omega(dialog) -> bool:
    try:
        from core.download_engine import ENGINE_OMEGA, get_selected_download_engine

        return get_selected_download_engine(getattr(dialog, "settings", None)) == ENGINE_OMEGA
    except Exception as err:
        logger.debug("[settings] could not read download engine, assuming omega_factor: %s", err)
        return True


def refresh_download_speed_range_hint(dialog) -> None:
    """Rewrite the slider-range hint from live widget/settings state.

    Describes which base drives the display range (manual max vs the
    Auto observed estimate / 20 MB/s default), whether the range was
    expanded to include the current limit, and -- honestly -- that an
    observed speed is CDN/proxy delivery speed, not line capacity.
    No-op when the hint widget does not exist or is deleted (lazy page).
    Under DepotDownloaderMod the caller (``refresh_download_policy_controls``)
    overwrites this with the DDM text.
    """
    hint = _alive_widget(dialog, "download_speed_limit_range_hint_lbl")
    if hint is None:
        return
    settings = getattr(dialog, "settings", None)
    try:
        from utils.settings import (
            DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS,
            download_speed_slider_tick_to_mbps,
            format_download_speed_limit_mbps,
            get_download_speed_limit_mbps,
            get_download_speed_max_mbps,
            get_download_speed_observed_max_mbps,
            get_download_speed_range_mode,
            normalize_download_speed_max_mbps,
        )

        auto_cb = _alive_widget(dialog, "download_speed_limit_auto_checkbox")
        if auto_cb is not None:
            try:
                is_auto = bool(auto_cb.isChecked())
            except (RuntimeError, AttributeError):
                is_auto = get_download_speed_range_mode(settings) == "auto"
        else:
            is_auto = get_download_speed_range_mode(settings) == "auto"
        spin = _alive_widget(dialog, "download_speed_limit_max_spinbox")
        if spin is not None:
            try:
                manual_max = normalize_download_speed_max_mbps(spin.value())
            except (RuntimeError, AttributeError, TypeError, ValueError, OverflowError):
                manual_max = get_download_speed_max_mbps(settings)
        else:
            manual_max = get_download_speed_max_mbps(settings)
        reset_pending = bool(getattr(dialog, "_download_speed_observed_reset_pending", False))
        observed = 0 if reset_pending else get_download_speed_observed_max_mbps(settings)
        auto_base = observed if observed > 0 else DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS
        slider = _alive_widget(dialog, "download_speed_limit_slider")
        range_max = getattr(dialog, "_download_speed_limit_range_mbps", None)
        # The pending exact scalar is authoritative (ticks are display
        # only and may not even represent it at the current range); the
        # tick conversion is only a fallback for a page that never set it.
        pending_mbps = getattr(dialog, "_download_speed_limit_pending_mbps", None)
        if pending_mbps is not None:
            try:
                current_mbps = float(pending_mbps)
            except (TypeError, ValueError, OverflowError):
                current_mbps = get_download_speed_limit_mbps(settings)
        elif slider is not None and range_max is not None:
            try:
                current_mbps = download_speed_slider_tick_to_mbps(slider.value(), range_max)
            except (RuntimeError, TypeError, ValueError, OverflowError):
                current_mbps = get_download_speed_limit_mbps(settings)
        else:
            current_mbps = get_download_speed_limit_mbps(settings)
            if range_max is None:
                from utils.settings import get_download_speed_effective_range_max_mbps

                range_max = get_download_speed_effective_range_max_mbps(settings)
        range_text = format_download_speed_limit_mbps(range_max)
        expanded = float(range_max) > float(manual_max if not is_auto else auto_base)
        truthful = (
            "Observed speed reflects what the Steam CDN/proxy path actually "
            "delivered during normal downloads, not your line capacity."
        )
        if is_auto:
            if observed > 0:
                head = (
                    f"Auto range: fastest sustained uncapped speed observed so "
                    f"far ≈ {format_download_speed_limit_mbps(observed)}."
                )
            else:
                head = (
                    "Auto range: default maximum "
                    f"{format_download_speed_limit_mbps(DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)} "
                    "until an uncapped download is observed; no speed-test "
                    "traffic is generated."
                )
            body = head
            if expanded:
                body += (
                    f" Range expanded to {range_text} to include your current "
                    f"limit of {format_download_speed_limit_mbps(current_mbps)}; the "
                    "limit itself is unchanged."
                )
            else:
                body += f" Slider range is 0–{range_text}."
            hint.setText(f"{body} {truthful}")
        else:
            body = (
                f"Manual max {format_download_speed_limit_mbps(manual_max)} sets the "
                "slider range only — it does not cap downloads and does not "
                f"change your current limit of {format_download_speed_limit_mbps(current_mbps)}."
            )
            if expanded:
                body += (
                    f" Display range expanded to {range_text} so your current "
                    "limit stays reachable; your limit itself is unchanged."
                )
            else:
                body += f" Slider range is 0–{range_text}."
            hint.setText(body)
        hint.setToolTip(_SPEED_RANGE_TOOLTIP_AUTO if is_auto else _SPEED_RANGE_TOOLTIP_MANUAL)
    except Exception as err:
        logger.debug("[settings] could not refresh speed range hint: %s", err)


def refresh_download_policy_controls(dialog) -> None:
    """Sync the Downloads tab's engine-specific controls with the selected engine.

    Safe to call when the Downloads page has not been built yet, or when
    some of its widgets have already been destroyed (lazy Settings pages):
    missing/deleted widgets are simply skipped.  Disabled controls keep
    their current values so switching engines never overwrites the other
    engine's saved preference.
    """
    is_omega = _selected_is_omega(dialog)

    accent = str(getattr(dialog, "accent_color", "") or "#C06C84")
    _ov, _ink = _dialog_surface(dialog)
    grey = f"rgba({_ov}, 0.28)"
    label_on = f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;"
    label_off = f"color: rgba({_ov}, 0.45); font-size: 9.5pt; font-weight: 500; border: none; background: transparent;"
    value_on = f"color: rgba({_ov}, 0.8); font-size: 9pt; font-weight: bold; border: none; background: transparent;"
    value_off = f"color: rgba({_ov}, 0.4); font-size: 9pt; font-weight: bold; border: none; background: transparent;"
    hint_style = f"color: rgba({_ov}, 0.55); font-size: 8.5pt; border: none; background: transparent;"

    # Concurrent downloads: DepotDownloaderMod only (exact fixed count).
    max_slider = _alive_widget(dialog, "max_downloads_slider")
    if max_slider is not None:
        max_slider.setEnabled(not is_omega)
        max_slider.setStyleSheet(_horizontal_slider_style(accent if not is_omega else grey, track=f"rgba({_ov}, 0.14)"))
        max_slider.setToolTip(_MAX_DL_TOOLTIP_OMEGA if is_omega else _MAX_DL_TOOLTIP_DDM)
    max_label = _alive_widget(dialog, "max_downloads_label")
    if max_label is not None:
        max_label.setText(
            "Concurrent Downloads (DDM only):" if is_omega else "Concurrent Downloads:"
        )
        max_label.setStyleSheet(label_off if is_omega else label_on)
        max_label.setToolTip(_MAX_DL_TOOLTIP_OMEGA if is_omega else _MAX_DL_TOOLTIP_DDM)
    max_value = _alive_widget(dialog, "max_downloads_val_lbl")
    if max_value is not None:
        max_value.setEnabled(not is_omega)
        max_value.setStyleSheet(value_off if is_omega else value_on)
    max_hint = _alive_widget(dialog, "max_downloads_hint_lbl")
    if max_hint is not None:
        max_hint.setText(_MAX_DL_HINT_OMEGA if is_omega else _MAX_DL_HINT_DDM)
        max_hint.setStyleSheet(hint_style)

    # Download speed limit: omega_factor only.
    speed_slider = _alive_widget(dialog, "download_speed_limit_slider")
    if speed_slider is not None:
        speed_slider.setEnabled(is_omega)
        speed_slider.setStyleSheet(_horizontal_slider_style(accent if is_omega else grey, track=f"rgba({_ov}, 0.14)"))
        speed_slider.setToolTip(_SPEED_TOOLTIP_DDM if not is_omega else _SPEED_TOOLTIP_OMEGA)
        # Keep the accessible description engine-accurate alongside the tooltip.
        speed_slider.setAccessibleDescription(
            _SPEED_TOOLTIP_DDM if not is_omega else _SPEED_TOOLTIP_OMEGA
        )
    speed_label = _alive_widget(dialog, "download_speed_limit_label")
    if speed_label is not None:
        speed_label.setText(
            "Download Speed Limit:" if is_omega else "Download Speed Limit (Omega only):"
        )
        speed_label.setStyleSheet(label_on if is_omega else label_off)
        speed_label.setToolTip(_SPEED_TOOLTIP_DDM if not is_omega else _SPEED_TOOLTIP_OMEGA)
    speed_value = _alive_widget(dialog, "download_speed_limit_val_lbl")
    if speed_value is not None:
        speed_value.setEnabled(is_omega)
        speed_value.setStyleSheet(value_on if is_omega else value_off)
    speed_hint = _alive_widget(dialog, "download_speed_limit_hint_lbl")
    if speed_hint is not None:
        speed_hint.setText(_SPEED_HINT_OMEGA if is_omega else _SPEED_HINT_DDM)
        speed_hint.setStyleSheet(hint_style)

    # Slider-range controls (Auto toggle, manual max, reset estimate) are
    # omega_factor-only like the limit itself.  The manual max spinbox is
    # additionally disabled while Auto is checked (Auto ignores it).
    # Disabled controls keep their values, so a DDM spell never overwrites
    # the stored mode/manual max/observed estimate.
    auto_cb = _alive_widget(dialog, "download_speed_limit_auto_checkbox")
    auto_checked = False
    if auto_cb is not None:
        try:
            auto_checked = bool(auto_cb.isChecked())
        except (RuntimeError, AttributeError):
            auto_checked = False
        auto_cb.setEnabled(is_omega)
        auto_cb.setToolTip(_SPEED_RANGE_TOOLTIP_AUTO)
    max_spin = _alive_widget(dialog, "download_speed_limit_max_spinbox")
    if max_spin is not None:
        max_spin.setEnabled(is_omega and not auto_checked)
        max_spin.setToolTip(_SPEED_RANGE_TOOLTIP_MANUAL)
    max_spin_label = _alive_widget(dialog, "download_speed_limit_max_label")
    if max_spin_label is not None:
        max_spin_label.setStyleSheet(label_on if (is_omega and not auto_checked) else label_off)
        max_spin_label.setToolTip(_SPEED_RANGE_TOOLTIP_MANUAL)
    reset_btn = _alive_widget(dialog, "download_speed_limit_auto_reset_btn")
    if reset_btn is not None:
        reset_btn.setEnabled(is_omega)
        reset_btn.setToolTip(
            "Clear the observed-speed estimate (saved when Settings is "
            "saved). Auto range then falls back to the 20 MB/s default; "
            "your speed limit and manual max are unchanged."
        )
    range_hint = _alive_widget(dialog, "download_speed_limit_range_hint_lbl")
    if range_hint is not None:
        range_hint.setStyleSheet(hint_style)
        if is_omega:
            refresh_download_speed_range_hint(dialog)
        else:
            range_hint.setText(_SPEED_RANGE_HINT_DDM)
            range_hint.setToolTip(_SPEED_RANGE_TOOLTIP_MANUAL)


def create_downloads_tab(dialog) -> QWidget:
    """Create the Downloads settings tab: General, Depot selection and Cached sub-tabs."""
    tab = QWidget()
    layout = QVBoxLayout(tab)
    layout.setContentsMargins(12, 10, 12, 10)
    layout.setSpacing(8)

    # Create sub-tabs inside Downloads
    dl_subtabs = QTabWidget()
    dl_subtabs.setUsesScrollButtons(True)
    bg_color = dialog.settings.value("background_color", "#141416")
    _ov, _ink = _dialog_surface(dialog)
    dl_subtabs.setStyleSheet(f"""
        QTabWidget::pane {{
            border: none;
        }}
        QTabBar::tab {{
            background: {bg_color};
            color: rgba({_ov}, 0.6);
            padding: 6px 14px;
            border: none;
            font-weight: bold;
            font-size: 9pt;
        }}
        QTabBar::tab:selected {{
            color: {dialog.accent_color};
            border-bottom: 2px solid {dialog.accent_color};
        }}
        QTabBar::tab:hover {{
            color: {_ink};
        }}
    """)

    # ── Subtab 1: General ──
    general_widget = QWidget()
    gen_layout = QVBoxLayout(general_widget)
    gen_layout.setContentsMargins(0, 8, 0, 0)
    gen_layout.setSpacing(16)

    # Download Settings Card
    dl_card, dl_layout = dialog._create_card_frame("Download Settings")
    dl_layout.setSpacing(8)

    library_tooltip = "Detect Steam libraries and let you choose where to install games."
    if sys.platform == "linux":
        library_tooltip += " On Linux, this also enables SLSsteam integration for those installs."

    dialog.library_mode_checkbox = create_checkbox_setting(
        "Limit Downloads to Steam Libraries",
        "library_mode",
        False,
        dialog,
        library_tooltip,
    )
    dl_layout.addWidget(dialog.library_mode_checkbox)

    # LanCache Detection Toggle
    dialog.use_lancache_checkbox = create_checkbox_setting(
        "Game File Transfer over Local Network:",
        "use_lancache",
        True,
        dialog,
        "If this is enabled, Steam allows to transfer game files from other PCs on your local network, reducing your Internet traffic while downloading or updating a game",
    )
    dl_layout.addWidget(dialog.use_lancache_checkbox)

    dl_layout.addSpacing(8)

    # Default download behavior (only meaningful with AT0-M on; otherwise ASSella).
    act_row = QHBoxLayout()
    act_row.setContentsMargins(2, 2, 2, 2)
    act_row.setSpacing(10)
    act_title = QLabel("Default Download Behavior:")
    act_title.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    act_title.setToolTip("What happens when you start a download. Needs AT0-M; without it ASSella downloads the game.")
    act_row.addWidget(act_title, 1)
    combo = ModernComboBox()
    combo.setCursor(Qt.CursorShape.PointingHandCursor)
    combo.addItem("Always ask", "ask")
    combo.addItem("Start Native (at0-m)", "native")
    combo.addItem("Start ASSella", "assella")
    dialog.at0m_download_action_combo = combo
    dialog.vapor_download_action_combo = combo
    at0m_on = dialog.settings.value("enable_at0m", dialog.settings.value("enable_vapor", False, type=bool), type=bool)
    saved = dialog.settings.value(
        "at0m_default_download_action",
        dialog.settings.value("vapor_default_download_action", "ask", type=str),
        type=str,
    )
    if not at0m_on:
        saved = "assella"
    idx = combo.findData(saved)
    combo.setCurrentIndex(idx if idx >= 0 else 0)
    combo.setEnabled(bool(at0m_on))

    def _save_action(_i):
        val = combo.currentData()
        for k in ("at0m_default_download_action", "vapor_default_download_action", "native_steam_default_action"):
            dialog.settings.setValue(k, val)

    combo.currentIndexChanged.connect(_save_action)
    if not at0m_on:
        _save_action(0)
    size_control(combo, "md")
    act_row.addWidget(combo)
    dl_layout.addLayout(act_row)

    # Inputs Grid for Download Settings (Download Location, Max Downloads)
    loc_row = QHBoxLayout()
    loc_row.setContentsMargins(2, 2, 2, 2)
    loc_row.setSpacing(10)

    dl_dir_label = QLabel("Preferred Library:")
    dl_dir_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    dl_dir_label.setToolTip("The library every picker starts on. With \"Ask every time\" off, downloads go here without asking.")
    loc_row.addWidget(dl_dir_label, 1)

    dialog.dl_location_combo = ModernComboBox()
    dialog.dl_location_combo.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.dl_location_combo.addItem("No preference", "")

    def _fmt_path(p: str) -> str:
        if not p or p in ("Ask Every Time", "No preference"):
            return "No preference"
        norm = os.path.normpath(p)
        parts = [x for x in norm.split(os.sep) if x]
        if len(parts) >= 2:
            short = f".{parts[-2]}/{parts[-1]}"
        elif parts:
            short = f".{parts[-1]}"
        else:
            short = norm
        if len(short) > 22:
            short = short[:19] + "..."
        return short

    # Load detected Steam libraries
    from core import steam_helpers
    detected_libs = steam_helpers.get_steam_libraries()
    for lib in detected_libs:
        dialog.dl_location_combo.addItem(_fmt_path(lib), lib)

    dialog.dl_location_combo.addItem("Custom Folder...", "custom")

    # Load saved value (default is "Ask Every Time" / "")
    current_val = dialog.settings.value("default_download_directory", "")
    if current_val and is_blacklisted_system_path(current_val):
        dialog.settings.setValue("default_download_directory", "")
        current_val = ""

    if not current_val:
        dialog.dl_location_combo.setCurrentIndex(0)
    elif current_val in detected_libs:
        idx = dialog.dl_location_combo.findData(current_val)
        if idx >= 0:
            dialog.dl_location_combo.setCurrentIndex(idx)
    else:
        lbl = _fmt_path(current_val) if is_valid_download_directory(current_val) else f"[Offline] {_fmt_path(current_val)}"
        dialog.dl_location_combo.insertItem(1, lbl, current_val)
        dialog.dl_location_combo.setCurrentIndex(1)

    dialog._prev_dl_location_idx = dialog.dl_location_combo.currentIndex()

    def on_dl_location_changed(index):
        data = dialog.dl_location_combo.itemData(index)
        if data == "custom":
            path = ThemedFileDialog.getExistingDirectory(dialog, "Select Custom Download Location")
            if path:
                norm = normalize_to_library_root(path)
                if is_valid_download_directory(norm):
                    steam_helpers.ensure_steam_library(norm)
                    existing_idx = dialog.dl_location_combo.findData(norm)
                    if existing_idx >= 0:
                        dialog.dl_location_combo.setCurrentIndex(existing_idx)
                        dialog._prev_dl_location_idx = existing_idx
                    else:
                        insert_pos = dialog.dl_location_combo.count() - 1
                        dialog.dl_location_combo.insertItem(insert_pos, _fmt_path(norm), norm)
                        dialog.dl_location_combo.setCurrentIndex(insert_pos)
                        dialog._prev_dl_location_idx = insert_pos
                else:
                    ThemedMessageBox.warning(
                        dialog,
                        "Invalid Location",
                        "System temporary directories (/tmp, AppImage mounts, etc.) cannot be used as a download location.",
                    )
                    dialog.dl_location_combo.blockSignals(True)
                    dialog.dl_location_combo.setCurrentIndex(dialog._prev_dl_location_idx)
                    dialog.dl_location_combo.blockSignals(False)
            else:
                dialog.dl_location_combo.blockSignals(True)
                dialog.dl_location_combo.setCurrentIndex(dialog._prev_dl_location_idx)
                dialog.dl_location_combo.blockSignals(False)
        else:
            dialog._prev_dl_location_idx = index

    dialog.dl_location_combo.currentIndexChanged.connect(on_dl_location_changed)
    size_control(dialog.dl_location_combo, "md")
    loc_row.addWidget(dialog.dl_location_combo)
    dl_layout.addLayout(loc_row)

    # Works with the preferred library above and with "Remember choice" in the
    # pickers (utils/library_choice.py). Both write instantly.
    from utils.library_choice import KEY_ASK, ask_each_time, set_preferences

    dialog.ask_library_checkbox = create_checkbox_setting(
        "Ask which library every time",
        KEY_ASK,
        True,
        dialog,
        "Show the library picker for each download. Off: use the preferred library without asking. "
        "\"Remember choice\" in a picker turns this off.",
    )
    dialog.ask_library_checkbox.setChecked(ask_each_time(dialog.settings))
    dl_layout.addWidget(dialog.ask_library_checkbox)

    def _sync_library_prefs(*_):
        path = dialog.dl_location_combo.currentData() or ""
        if path == "custom":
            return
        has_pref = bool(path)
        if not has_pref and not dialog.ask_library_checkbox.isChecked():
            dialog.ask_library_checkbox.blockSignals(True)
            dialog.ask_library_checkbox.setChecked(True)
            dialog.ask_library_checkbox.blockSignals(False)
        dialog.ask_library_checkbox.setLocked(
            not has_pref, "Pick a preferred library first; without one ASSella always asks." if not has_pref else None
        )
        set_preferences(path, dialog.ask_library_checkbox.isChecked(), dialog.settings)

    dialog.dl_location_combo.currentIndexChanged.connect(_sync_library_prefs)
    dialog.ask_library_checkbox.toggled.connect(_sync_library_prefs)
    _sync_library_prefs()

    from utils import desktop_shortcuts

    if desktop_shortcuts.supported():
        dialog.desktop_shortcut_checkbox = create_checkbox_setting(
            "Create a desktop shortcut after install",
            desktop_shortcuts.SETTING_AFTER_INSTALL,
            False,
            dialog,
            "Adds each game ASSella downloads to your app menu, with its SteamGridDB icon. "
            "The shortcut starts the game through Steam. Also available per game: Game Details -> Tools -> Desktop.",
        )
        dl_layout.addWidget(dialog.desktop_shortcut_checkbox)

    # Download speed limit (omega_factor only), in the place formerly
    # occupied by the removed adaptive limiter. The persisted value is
    # fractional decimal MB/s (see utils.settings); 0 = Unlimited.
    #
    # The slider widget itself always spans 0..1000 ticks; those ticks
    # are mapped onto a display *range* (manual max in Manual mode, the
    # Auto observed estimate -- 20 MB/s default -- in Auto mode, expanded
    # to include the current limit).  Enter 15 as the manual max and the
    # slider resolves 0..15 MB/s in 0.015 MB/s steps instead of 1 MB/s
    # steps over 0..1000.  The range only sizes the slider: it never caps
    # a download and changing it never rewrites the configured limit.
    # Mode/manual/reset are pending state persisted by
    # SettingsDialog._save_download_settings, exactly like the limit.
    from utils.settings import (
        DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS,
        DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS,
        download_speed_limit_mbps_to_slider_tick,
        download_speed_slider_tick_to_mbps,
        format_download_speed_limit_mbps,
        get_download_speed_effective_range_max_mbps,
        get_download_speed_limit_mbps,
        get_download_speed_max_mbps,
        get_download_speed_observed_max_mbps,
        get_download_speed_range_mode,
        normalize_download_speed_max_mbps,
        normalize_max_downloads,
    )

    speed_limit_layout = QHBoxLayout()
    speed_limit_layout.setContentsMargins(2, 2, 2, 2)
    speed_limit_layout.setSpacing(10)

    speed_limit_label = QLabel("Download Speed Limit:")
    speed_limit_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    speed_limit_label.setToolTip(_SPEED_TOOLTIP_OMEGA)
    speed_limit_layout.addWidget(speed_limit_label)
    dialog.download_speed_limit_label = speed_limit_label

    dialog.download_speed_limit_slider = QSlider(Qt.Orientation.Horizontal)
    dialog.download_speed_limit_slider.setRange(0, DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS)
    dialog.download_speed_limit_slider.setSingleStep(1)
    dialog.download_speed_limit_slider.setPageStep(100)
    dialog.download_speed_limit_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
    dialog.download_speed_limit_slider.setTickInterval(100)
    dialog.download_speed_limit_slider.setStyleSheet(_horizontal_slider_style(dialog.accent_color, track=f"rgba({_ov}, 0.14)"))
    dialog.download_speed_limit_slider.setToolTip(_SPEED_TOOLTIP_OMEGA)
    # Accessible labelling: the visible label is the slider's buddy, and
    # name/description carry the units, the 0 = Unlimited meaning and the
    # next-job timing for assistive technology.
    speed_limit_label.setBuddy(dialog.download_speed_limit_slider)
    dialog.download_speed_limit_slider.setAccessibleDescription(_SPEED_TOOLTIP_OMEGA)

    # Live display range (MB/s) shared with the save path / engine note,
    # plus the authoritative pending limit: the *exact* stored scalar.
    # The slider tick below is computed from it for display only -- at
    # some ranges the exact value has no exact tick (0.015 MB/s at a
    # 1000 MB/s range renders at tick 1, the minimum positive tick, so
    # it neither looks Unlimited nor gets stuck un-clearable at tick 0;
    # 12.9 at a 1000 MB/s range renders at tick 13), and nothing may
    # requantize the pending value from that tick unless the user
    # genuinely moves the slider.
    dialog._download_speed_limit_range_mbps = get_download_speed_effective_range_max_mbps(dialog.settings)
    dialog._download_speed_observed_reset_pending = False
    current_speed_mbps = get_download_speed_limit_mbps(dialog.settings)
    dialog._download_speed_limit_pending_mbps = current_speed_mbps
    dialog.download_speed_limit_slider.setValue(
        download_speed_limit_mbps_to_slider_tick(
            current_speed_mbps, dialog._download_speed_limit_range_mbps
        )
    )

    dialog.download_speed_limit_val_lbl = QLabel(
        format_download_speed_limit_mbps(current_speed_mbps)
    )
    dialog.download_speed_limit_val_lbl.setStyleSheet(f"color: rgba({_ov}, 0.8); font-size: 9pt; font-weight: bold; border: none; background: transparent;")
    dialog.download_speed_limit_val_lbl.setFixedWidth(96)

    def _live_speed_mbps() -> float:
        # Authoritative pending scalar if set (exact stored value, or
        # the tick value of the user's last genuine slider move); the
        # tick conversion is only a fallback for an unset pending value.
        pending = getattr(dialog, "_download_speed_limit_pending_mbps", None)
        if pending is not None:
            return float(pending)
        return download_speed_slider_tick_to_mbps(
            dialog.download_speed_limit_slider.value(),
            getattr(dialog, "_download_speed_limit_range_mbps", None),
        )

    def _update_speed_accessible(mbps: float) -> None:
        text = format_download_speed_limit_mbps(mbps)
        dialog.download_speed_limit_slider.setAccessibleName(
            f"Download Speed Limit: {text}"
        )
        dialog.download_speed_limit_val_lbl.setAccessibleName(
            "Download speed limit value"
        )
        dialog.download_speed_limit_val_lbl.setAccessibleDescription(
            "Unlimited — no speed limit"
            if mbps == 0
            else f"{text[:-len(' MB/s')]} decimal megabytes per second"
        )

    _update_speed_accessible(current_speed_mbps)

    def _on_speed_limit_changed(val: int) -> None:
        # A genuine slider move is the *only* path that quantizes the
        # chosen cap to the tick grid (range changes block signals, so
        # they never reach here).  Moving the slider never recomputes
        # the range: the mapping stays stable while dragging.
        mbps = download_speed_slider_tick_to_mbps(
            val, getattr(dialog, "_download_speed_limit_range_mbps", None)
        )
        dialog._download_speed_limit_pending_mbps = mbps
        dialog.download_speed_limit_val_lbl.setText(format_download_speed_limit_mbps(mbps))
        _update_speed_accessible(mbps)

    dialog.download_speed_limit_slider.valueChanged.connect(_on_speed_limit_changed)
    speed_limit_layout.addWidget(dialog.download_speed_limit_slider, 1)
    speed_limit_layout.addWidget(dialog.download_speed_limit_val_lbl)
    dl_layout.addLayout(speed_limit_layout)

    # Range controls: Auto toggle, manual max spinbox (next to the
    # slider's range), and a reset for the observed estimate.  Unchecking
    # Auto makes the spinbox the manual override; checking Auto disables
    # it (its value is preserved) and the range follows the estimate.
    speed_range_layout = QHBoxLayout()
    speed_range_layout.setContentsMargins(2, 2, 2, 2)
    speed_range_layout.setSpacing(10)

    speed_range_label = QLabel("Slider range:")
    speed_range_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    speed_range_label.setToolTip(_SPEED_RANGE_TOOLTIP_AUTO)
    speed_range_layout.addWidget(speed_range_label)

    dialog.download_speed_limit_auto_checkbox = QCheckBox("Auto")
    dialog.download_speed_limit_auto_checkbox.setChecked(
        get_download_speed_range_mode(dialog.settings) == "auto"
    )
    dialog.download_speed_limit_auto_checkbox.setToolTip(_SPEED_RANGE_TOOLTIP_AUTO)
    dialog.download_speed_limit_auto_checkbox.setAccessibleName("Auto slider range")
    speed_range_layout.addWidget(dialog.download_speed_limit_auto_checkbox)

    speed_max_label = QLabel("Manual max:")
    speed_max_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    speed_max_label.setToolTip(_SPEED_RANGE_TOOLTIP_MANUAL)
    speed_range_layout.addWidget(speed_max_label)
    dialog.download_speed_limit_max_label = speed_max_label

    dialog.download_speed_limit_max_spinbox = QSpinBox()
    dialog.download_speed_limit_max_spinbox.setRange(1, 1000)
    dialog.download_speed_limit_max_spinbox.setSingleStep(1)
    dialog.download_speed_limit_max_spinbox.setSuffix(" MB/s")
    dialog.download_speed_limit_max_spinbox.setValue(get_download_speed_max_mbps(dialog.settings))
    dialog.download_speed_limit_max_spinbox.setFixedWidth(118)
    dialog.download_speed_limit_max_spinbox.setStyleSheet(f"""
        QSpinBox {{
            background-color: rgba({_ov}, 0.05);
            border: 1px solid rgba({_ov}, 0.2);
            border-radius: 8px;
            padding: 4px 8px;
            color: {_ink};
            font-size: 8.5pt;
        }}
        QSpinBox:focus {{
            border: 2px solid {dialog.accent_color};
        }}
    """)
    dialog.download_speed_limit_max_spinbox.setToolTip(_SPEED_RANGE_TOOLTIP_MANUAL)
    dialog.download_speed_limit_max_spinbox.setAccessibleName("Manual slider range maximum")
    dialog.download_speed_limit_max_spinbox.setAccessibleDescription(_SPEED_RANGE_TOOLTIP_MANUAL)
    speed_max_label.setBuddy(dialog.download_speed_limit_max_spinbox)
    speed_range_layout.addWidget(dialog.download_speed_limit_max_spinbox)

    dialog.download_speed_limit_auto_reset_btn = QPushButton("Reset estimate")
    dialog.download_speed_limit_auto_reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.download_speed_limit_auto_reset_btn.setToolTip(
        "Clear the observed-speed estimate (saved when Settings is "
        "saved). Auto range then falls back to the 20 MB/s default; "
        "your speed limit and manual max are unchanged."
    )
    speed_range_layout.addWidget(dialog.download_speed_limit_auto_reset_btn)
    speed_range_layout.addStretch()
    dl_layout.addLayout(speed_range_layout)

    def _apply_speed_range(new_range_mbps: float, preserve_mbps: float) -> None:
        new_range = float(new_range_mbps)
        if not (new_range > 0):
            new_range = float(DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)
        new_range = max(1.0, min(1000.0, new_range))
        dialog._download_speed_limit_range_mbps = new_range
        # The preserved scalar stays authoritative and exact; only its
        # tick *display* is recomputed (signals blocked, so the genuine-
        # move handler cannot requantize it).
        dialog._download_speed_limit_pending_mbps = float(preserve_mbps)
        slider = dialog.download_speed_limit_slider
        slider.blockSignals(True)
        try:
            slider.setValue(download_speed_limit_mbps_to_slider_tick(preserve_mbps, new_range))
        finally:
            slider.blockSignals(False)
        dialog.download_speed_limit_val_lbl.setText(
            format_download_speed_limit_mbps(preserve_mbps)
        )
        _update_speed_accessible(float(preserve_mbps))
        refresh_download_speed_range_hint(dialog)

    def _recompute_speed_range() -> None:
        # Preserve the exact pending value: the new range must expand
        # to include it, never silently lower or requantize it.
        current = _live_speed_mbps()
        if dialog.download_speed_limit_auto_checkbox.isChecked():
            observed = (
                0
                if getattr(dialog, "_download_speed_observed_reset_pending", False)
                else get_download_speed_observed_max_mbps(dialog.settings)
            )
            base = float(observed) if observed > 0 else float(DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)
        else:
            base = float(
                normalize_download_speed_max_mbps(dialog.download_speed_limit_max_spinbox.value())
            )
        _apply_speed_range(max(base, current), current)

    def _on_speed_auto_toggled(checked: bool) -> None:
        dialog.download_speed_limit_max_spinbox.setEnabled(not checked)
        _recompute_speed_range()

    def _on_speed_max_changed(_val: int) -> None:
        _recompute_speed_range()

    def _on_speed_reset_estimate() -> None:
        dialog._download_speed_observed_reset_pending = True
        _recompute_speed_range()

    dialog.download_speed_limit_auto_checkbox.toggled.connect(_on_speed_auto_toggled)
    dialog.download_speed_limit_max_spinbox.valueChanged.connect(_on_speed_max_changed)
    dialog.download_speed_limit_auto_reset_btn.clicked.connect(_on_speed_reset_estimate)

    dialog.download_speed_limit_hint_lbl = QLabel(_SPEED_HINT_OMEGA)
    dialog.download_speed_limit_hint_lbl.setWordWrap(True)
    dialog.download_speed_limit_hint_lbl.setStyleSheet(f"color: rgba({_ov}, 0.55); font-size: 8.5pt; border: none; background: transparent;")
    dl_layout.addWidget(dialog.download_speed_limit_hint_lbl)

    dialog.download_speed_limit_range_hint_lbl = QLabel("")
    dialog.download_speed_limit_range_hint_lbl.setWordWrap(True)
    dialog.download_speed_limit_range_hint_lbl.setStyleSheet(f"color: rgba({_ov}, 0.55); font-size: 8.5pt; border: none; background: transparent;")
    dl_layout.addWidget(dialog.download_speed_limit_range_hint_lbl)
    refresh_download_speed_range_hint(dialog)

    # Concurrent downloads: DepotDownloaderMod only, exact fixed count.
    slider_layout = QHBoxLayout()
    slider_layout.setContentsMargins(2, 2, 2, 2)
    slider_layout.setSpacing(10)

    max_dl_label = QLabel("Concurrent Downloads:")
    max_dl_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    max_dl_label.setToolTip(_MAX_DL_TOOLTIP_DDM)
    slider_layout.addWidget(max_dl_label)
    dialog.max_downloads_label = max_dl_label

    dialog.max_downloads_slider = QSlider(Qt.Orientation.Horizontal)
    dialog.max_downloads_slider.setRange(1, 30)
    dialog.max_downloads_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
    dialog.max_downloads_slider.setTickInterval(1)
    dialog.max_downloads_slider.setStyleSheet(_horizontal_slider_style(dialog.accent_color, track=f"rgba({_ov}, 0.14)"))
    dialog.max_downloads_slider.setToolTip(_MAX_DL_TOOLTIP_DDM)

    # Shared finite/bounded normalization: nan/inf/garbage fall back to 8
    # instead of raising out of the lazy page build.
    current_max = normalize_max_downloads(dialog.settings.value("max_downloads", 8))
    dialog.max_downloads_slider.setValue(current_max)

    dialog.max_downloads_val_lbl = QLabel(str(dialog.max_downloads_slider.value()))
    dialog.max_downloads_val_lbl.setStyleSheet(f"color: rgba({_ov}, 0.8); font-size: 9pt; font-weight: bold; border: none; background: transparent;")
    dialog.max_downloads_val_lbl.setFixedWidth(30)

    def _on_max_downloads_changed(val: int) -> None:
        dialog.max_downloads_val_lbl.setText(str(val))

    dialog.max_downloads_slider.valueChanged.connect(_on_max_downloads_changed)

    slider_layout.addWidget(dialog.max_downloads_slider, 1)
    slider_layout.addWidget(dialog.max_downloads_val_lbl)
    dl_layout.addLayout(slider_layout)

    dialog.max_downloads_hint_lbl = QLabel(_MAX_DL_HINT_DDM)
    dialog.max_downloads_hint_lbl.setWordWrap(True)
    dialog.max_downloads_hint_lbl.setStyleSheet(f"color: rgba({_ov}, 0.55); font-size: 8.5pt; border: none; background: transparent;")
    dl_layout.addWidget(dialog.max_downloads_hint_lbl)

    # Enable/disable both sliders for the currently selected engine. The
    # Advanced tab's engine selector re-runs this while Settings is open.
    refresh_download_policy_controls(dialog)

    # If Advanced (and its engine status note) already exists, hook this
    # slider's capped/uncapped flips into that note so a missing-worker
    # fallback/refusal message stays accurate while Settings remains open.
    # Guarded on the note existing, so an unbuilt Advanced page is neither
    # built nor imported here.
    if getattr(dialog, "download_engine_status_note", None) is not None:
        try:
            from ui.dialogs.settings_tabs.advanced_tab import (
                install_download_engine_note_cap_sync,
            )

            install_download_engine_note_cap_sync(dialog)
        except Exception as err:
            logger.debug("[settings] could not install engine-note cap sync: %s", err)

    # Download Region (Steam Cell ID; 0 = Auto by geolocation)
    from PyQt6.QtGui import QIntValidator
    from utils.settings import (
        STEAM_DOWNLOAD_REGIONS,
        format_download_region,
        get_download_cell_id,
        resolve_download_region_cell,
    )

    region_row = QHBoxLayout()
    region_row.setContentsMargins(2, 2, 2, 2)
    region_row.setSpacing(10)

    region_label = QLabel("Download Region:")
    region_label.setStyleSheet(f"color: {_ink}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    region_tooltip = (
        "Steam CDN cell region. Auto (0) picks edges near your IP/proxy geolocation; "
        "override if ISP peering or GeoIP is suboptimal. This is only a routing hint "
        "and does not guarantee the nearest server or server locality. The saved "
        "region applies to the next download job; an already-running or resumed "
        "download keeps the region captured when it started."
    )
    region_label.setToolTip(region_tooltip)
    region_row.addWidget(region_label, 1)

    dialog.download_region_combo = ModernComboBox()
    dialog.download_region_combo.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.download_region_combo.setToolTip(region_tooltip)
    for label, cid in STEAM_DOWNLOAD_REGIONS:
        dialog.download_region_combo.addItem(label, cid)
    dialog.download_region_combo.addItem("Custom Cell ID...", "custom")

    dialog.download_cell_id_input = QLineEdit()
    dialog.download_cell_id_input.setPlaceholderText("Cell ID")
    dialog.download_cell_id_input.setValidator(QIntValidator(0, 999999, dialog.download_cell_id_input))
    dialog.download_cell_id_input.setFixedWidth(84)

    cur_cell = get_download_cell_id(dialog.settings)
    preset_idx = dialog.download_region_combo.findData(cur_cell)
    if preset_idx >= 0:
        dialog.download_region_combo.setCurrentIndex(preset_idx)
        dialog.download_cell_id_input.setVisible(False)
    else:
        custom_idx = dialog.download_region_combo.findData("custom")
        dialog.download_region_combo.setCurrentIndex(custom_idx if custom_idx >= 0 else 0)
        dialog.download_cell_id_input.setText(str(cur_cell))
        dialog.download_cell_id_input.setVisible(True)

    def _current_region_cell() -> int:
        # Single resolver shared with the save path: a blank/invalid
        # custom entry previews (and saves as) Auto/0, never the
        # previously stored region.
        return resolve_download_region_cell(
            dialog.download_region_combo.currentData(),
            dialog.download_cell_id_input.text(),
        )

    def _update_region_hint():
        display = format_download_region(_current_region_cell())
        dialog.download_region_hint_lbl.setText(
            f"Selected region: {display}. This region is a routing hint only "
            "and does not guarantee the nearest server or server locality. "
            "The saved region applies to the next download job; an "
            "already-running or resumed download keeps the region captured "
            "when it started."
        )

    def _on_region_changed(_idx):
        is_custom = dialog.download_region_combo.currentData() == "custom"
        dialog.download_cell_id_input.setVisible(is_custom)
        if is_custom and not dialog.download_cell_id_input.text().strip():
            dialog.download_cell_id_input.setFocus()
        _update_region_hint()

    dialog.download_region_combo.currentIndexChanged.connect(_on_region_changed)
    dialog.download_cell_id_input.textChanged.connect(lambda _t: _update_region_hint())
    size_control(dialog.download_region_combo, "md")
    region_row.addWidget(dialog.download_region_combo)
    region_row.addWidget(dialog.download_cell_id_input)
    dl_layout.addLayout(region_row)

    dialog.download_region_hint_lbl = QLabel("")
    dialog.download_region_hint_lbl.setWordWrap(True)
    dialog.download_region_hint_lbl.setStyleSheet(f"color: rgba({_ov}, 0.55); font-size: 8.5pt; border: none; background: transparent;")
    dl_layout.addWidget(dialog.download_region_hint_lbl)
    _update_region_hint()

    gen_layout.addWidget(dl_card)

    # Manifest & MRC Provider Card
    mrc_card, mrc_layout = dialog._create_card_frame("Manifest & MRC Provider (local)")
    mrc_layout.setSpacing(8)

    mrc_desc = QLabel(
        "Select the default way for ASSella to fetch manifests when updating games! (Default: Auto)"
    )
    mrc_desc.setStyleSheet(f"color: rgba({_ov}, 0.65); font-size: 8.5pt;")
    mrc_desc.setWordWrap(True)
    mrc_layout.addWidget(mrc_desc)

    # Row 1: Provider selection with test button & latency
    mrc_row = QHBoxLayout()
    mrc_row.setSpacing(10)

    dialog.manifest_provider_combo = ModernComboBox()
    dialog.manifest_provider_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
    dialog.manifest_provider_combo.addItem("Auto (Race ManifestDeX & Wudrm)", "auto")
    dialog.manifest_provider_combo.addItem("ManifestDeX", "manifestdex")
    dialog.manifest_provider_combo.addItem("Wudrm", "wudrm")
    dialog.manifest_provider_combo.addItem("SteamRun", "steamrun")
    dialog.manifest_provider_combo.addItem("OpenSteamTool*", "opensteamtool")
    from core.manifest_provider import active_provider_id

    hubcap_key_present = bool(str(dialog.settings.value("morrenus_api_key", "", type=str) or "").strip())
    bundle_prov = active_provider_id(dialog.settings)
    if hubcap_key_present and bundle_prov == "hubcap":
        dialog.manifest_provider_combo.addItem("Hubcap Manifest", "hubcap")

    current_provider = dialog.settings.value("manifest_provider", "auto", type=str).lower()
    idx = dialog.manifest_provider_combo.findData(current_provider)
    if idx >= 0:
        dialog.manifest_provider_combo.setCurrentIndex(idx)
    else:
        dialog.manifest_provider_combo.setCurrentIndex(0)
        if current_provider == "hubcap":
            dialog.settings.setValue("manifest_provider", "auto")

    def _on_provider_changed(index):
        val = dialog.manifest_provider_combo.currentData()
        dialog.settings.setValue("manifest_provider", val)

    dialog.manifest_provider_combo.currentIndexChanged.connect(_on_provider_changed)
    mrc_row.addWidget(dialog.manifest_provider_combo)

    test_btn = QPushButton("Test Provider")
    test_btn.setFixedHeight(30)
    test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    test_btn.setStyleSheet(f"""
        QPushButton {{
            background-color: rgba({_ov}, 0.08);
            border: 1px solid rgba({_ov}, 0.2);
            border-radius: 8px;
            padding: 6px 14px;
            color: {_ink};
            font-size: 8.5pt;
            font-weight: 600;
        }}
        QPushButton:hover {{
            background-color: rgba({_ov}, 0.16);
            border-color: {dialog.accent_color};
        }}
        QPushButton:pressed {{
            background-color: rgba({_ov}, 0.22);
            border-color: {dialog.accent_color};
        }}
        QPushButton:focus {{
            border: 2px solid {dialog.accent_color};
        }}
        QPushButton:disabled {{
            background-color: rgba({_ov}, 0.04);
            color: rgba({_ov}, 0.4);
            border-color: rgba({_ov}, 0.08);
        }}
    """)
    mrc_row.addWidget(test_btn)

    test_status_lbl = QLabel("")
    test_status_lbl.setStyleSheet("font-size: 8.5pt; font-weight: 500;")
    mrc_row.addWidget(test_status_lbl)

    mrc_row.addStretch()
    mrc_layout.addLayout(mrc_row)

    def _on_test_clicked():
        provider = dialog.manifest_provider_combo.currentData() or "auto"
        test_btn.setEnabled(False)
        test_status_lbl.setText("Testing latency...")
        test_status_lbl.setStyleSheet("color: #90CAF9; font-size: 8.5pt;")

        from utils.task_runner import TaskRunner
        if not hasattr(dialog, "_mrc_test_runner") or dialog._mrc_test_runner is None:
            dialog._mrc_test_runner = TaskRunner(dialog)

        def _on_test_done(result):
            test_btn.setEnabled(True)
            if isinstance(result, tuple) and len(result) == 3:
                ok, elapsed_ms, err_msg = result
                if ok:
                    test_status_lbl.setText(f"{elapsed_ms} ms")
                    test_status_lbl.setStyleSheet("color: #81C784; font-size: 8.5pt; font-weight: bold;")
                else:
                    test_status_lbl.setText(f"{err_msg or 'Failed'}")
                    test_status_lbl.setStyleSheet("color: #E57373; font-size: 8.5pt; font-weight: bold;")
            else:
                test_status_lbl.setText("Failed")
                test_status_lbl.setStyleSheet("color: #E57373; font-size: 8.5pt; font-weight: bold;")

        def _on_test_error(err_tuple):
            test_btn.setEnabled(True)
            test_status_lbl.setText("Failed")
            test_status_lbl.setStyleSheet("color: #E57373; font-size: 8.5pt; font-weight: bold;")

        from ui.dialogs.settings_tabs.provider_benchmark import benchmark_mrc_provider
        worker = dialog._mrc_test_runner.run(benchmark_mrc_provider, provider)
        worker.finished.connect(_on_test_done)
        worker.error.connect(_on_test_error)

    test_btn.clicked.connect(_on_test_clicked)

    gen_layout.addWidget(mrc_card)
    gen_layout.addStretch()
    # Scrollable, so wrapped descriptions get the height they need instead of
    # being squeezed (and clipped) when the window is short.
    dl_subtabs.addTab(_scrolled(general_widget), "General")

    # ── Subtab 2: Stealth ──
    from ui.dialogs.settings_tabs.stealth_tab import create_stealth_subtab

    dialog.dl_subtabs = dl_subtabs
    dialog.stealth_subtab_index = dl_subtabs.addTab(create_stealth_subtab(dialog), "Stealth")

    # ── Subtab 3: Depot selection ──
    hide_widget = QWidget()
    hide_layout = QVBoxLayout(hide_widget)
    hide_layout.setContentsMargins(0, 8, 0, 0)
    hide_layout.setSpacing(16)

    hide_card, hide_card_lay = dialog._create_card_frame("Depot Visibility Filter")

    desc_lbl = QLabel(
        "Highlighed buttons are Shown while unhighlited ones are hidden."
    )
    desc_lbl.setWordWrap(True)
    desc_lbl.setStyleSheet(f"color: rgba({_ov}, 0.7); font-size: 9pt; border: none; background: transparent;")
    hide_card_lay.addWidget(desc_lbl)
    hide_card_lay.addSpacing(6)

    grid = QGridLayout()
    grid.setSpacing(10)
    grid.setContentsMargins(4, 4, 4, 4)

    from utils.color_utils import get_best_foreground_color
    text_on_accent = get_best_foreground_color(dialog.accent_color, dark_color="#121214", light_color="#FFFFFF")

    def _apply_depot_btn_style(btn: QPushButton, active: bool):
        if active:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: {dialog.accent_color};
                    color: {text_on_accent};
                    border: 1px solid {dialog.accent_color};
                    border-radius: 8px;
                    font-weight: bold;
                    font-size: 9pt;
                    padding: 10px 4px;
                }}
                QPushButton:hover {{
                    border-color: {_ink};
                }}
                QPushButton:focus {{
                    border: 2px solid {_ink};
                }}
            """)
        else:
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba({_ov}, 0.05);
                    color: rgba({_ov}, 0.65);
                    border: 1px solid rgba({_ov}, 0.12);
                    border-radius: 8px;
                    font-weight: 500;
                    font-size: 9pt;
                    padding: 10px 4px;
                }}
                QPushButton:hover {{
                    background-color: rgba({_ov}, 0.09);
                    border-color: rgba({_ov}, 0.22);
                    color: {_ink};
                }}
                QPushButton:pressed {{
                    background-color: rgba({_ov}, 0.14);
                    color: {_ink};
                }}
                QPushButton:focus {{
                    border: 2px solid {dialog.accent_color};
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.04);
                    color: rgba({_ov}, 0.4);
                    border-color: rgba({_ov}, 0.08);
                }}
            """)

    depot_defs = [
        ("macos", "macOS", "hide_macos_depots", True, "Show or hide macOS platform depots"),
        ("android", "Android", "hide_android_depots", True, "Show or hide Android platform depots"),
        ("soundtracks", "Soundtracks / OST", "filter_soundtracks", True, "Show or hide soundtrack & OST depots"),
        ("windows", "Windows", "hide_windows_depots", False, "Show or hide Windows platform depots"),
        ("linux", "Linux", "hide_linux_depots", False, "Show or hide Linux platform depots"),
        ("artbooks", "Artbooks / Extras", "hide_artbooks_depots", True, "Show or hide artbook, wallpaper, and extra content depots"),
        ("demos", "Demos / Trials", "hide_demos_depots", True, "Show or hide demo and trial depots"),
        ("tools", "Tools / SDKs", "hide_tools_depots", True, "Show or hide developer tools, dedicated servers, and SDK depots"),
        ("search_blacklist", "Search Blacklist", "filter_search_blacklist", False, "Filter blacklisted keywords from manifest search"),
    ]

    platform_tags = ("windows", "linux", "macos", "android")
    dialog.depot_toggles = {}

    def make_toggle_handler(t, b):
        def handler(checked):
            if not checked and t in platform_tags:
                other_active = any(
                    dialog.depot_toggles[pt][0].isChecked()
                    for pt in platform_tags
                    if pt != t and pt in dialog.depot_toggles
                )
                if not other_active:
                    ThemedMessageBox.warning(
                        dialog,
                        "Platform Required",
                        "At least one platform depot type (Windows, Linux, macOS, or Android) must remain enabled so game files can be detected."
                    )
                    b.blockSignals(True)
                    b.setChecked(True)
                    b.blockSignals(False)
                    _apply_depot_btn_style(b, True)
                    return

                if t == "windows":
                    dlg = WindowsDepotWarningDialog(dialog, accent_color=dialog.accent_color)
                    if dlg.exec() != QDialog.DialogCode.Accepted:
                        b.blockSignals(True)
                        b.setChecked(True)
                        b.blockSignals(False)
                        _apply_depot_btn_style(b, True)
                        return

            _apply_depot_btn_style(b, checked)
        return handler

    for idx, (tag, label_text, skey, def_hidden, tip) in enumerate(depot_defs):
        r = idx // 3
        c = idx % 3

        is_hidden = dialog.settings.value(skey, def_hidden, type=bool)
        is_shown = not is_hidden

        btn = QPushButton(label_text)
        btn.setCheckable(True)
        btn.setChecked(is_shown)
        btn.setFixedHeight(44)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setToolTip(tip)
        _apply_depot_btn_style(btn, is_shown)

        btn.toggled.connect(make_toggle_handler(tag, btn))
        grid.addWidget(btn, r, c)
        dialog.depot_toggles[tag] = (btn, skey)

    if not any(dialog.depot_toggles[pt][0].isChecked() for pt in platform_tags if pt in dialog.depot_toggles):
        if "windows" in dialog.depot_toggles:
            win_btn = dialog.depot_toggles["windows"][0]
            win_btn.setChecked(True)
            _apply_depot_btn_style(win_btn, True)

    hide_card_lay.addLayout(grid)
    hide_layout.addWidget(hide_card)

    # ── Card 2: Depot Selection Dialog Display ──
    sel_card, sel_card_lay = dialog._create_card_frame("Depot Selection Dialog Display")
    dialog.show_hidden_depots_selector_checkbox = create_checkbox_setting(
        "Show Hidden Depots section by default",
        "show_hidden_depots_in_selector",
        False,
        dialog,
        "When enabled, the '▾ Hidden Depots' dropdown expander and filtered depots are visible by default in the depot selection window.",
    )
    sel_card_lay.addWidget(dialog.show_hidden_depots_selector_checkbox)
    dialog.classic_depot_selector_checkbox = create_checkbox_setting(
        "Use the classic depot selector",
        "use_classic_depot_selector",
        False,
        dialog,
        "Off by default: normal installs open the content view, with the base game, DLC, soundtracks "
        "and extras grouped on the left and their depots on the right. Turn this on for the original "
        "single-list window.",
    )
    sel_card_lay.addWidget(dialog.classic_depot_selector_checkbox)
    dialog.ignore_steam_demos_checkbox = create_checkbox_setting(
        "Ignore demos from Steam DLC mode",
        "ignore_steam_demos",
        False,
        dialog,
        "Hide Steam tab games whose names end with Demo or _demo when browsing Steam DLC mode.",
    )
    sel_card_lay.addWidget(dialog.ignore_steam_demos_checkbox)
    hide_layout.addWidget(sel_card)

    hide_layout.addStretch()
    dl_subtabs.addTab(_scrolled(hide_widget), "Depot selection")

    # Cached: built (and the caches read) only when the tab is first opened.
    cached_holder = QWidget()
    QVBoxLayout(cached_holder).setContentsMargins(0, 0, 0, 0)
    cached_index = dl_subtabs.addTab(cached_holder, "Cached")

    def _build_cached(index: int) -> None:
        if index != cached_index or cached_holder.layout().count():
            return
        from ui.dialogs.settings_tabs.cached_tab import create_cached_page

        cached_holder.layout().addWidget(create_cached_page(dialog))

    dl_subtabs.currentChanged.connect(_build_cached)

    if getattr(dialog, "_initial_subtab", "") == "stealth" and hasattr(dialog, "stealth_subtab_index"):
        dl_subtabs.setCurrentIndex(dialog.stealth_subtab_index)

    layout.addWidget(dl_subtabs)
    dialog.tab_widget.addTab(tab, "Downloads")
    return tab
