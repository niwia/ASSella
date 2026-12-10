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
        ENGINE_OMEGA,
        find_omega_binary,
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

    omega_bin = find_omega_binary()
    status_note = QLabel()
    status_note.setWordWrap(True)
    status_note.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 8.5pt; border: none; background: transparent;")

    def _refresh_engine_note():
        sel = dialog.download_engine_combo.currentData()
        if sel == ENGINE_OMEGA:
            if omega_bin:
                status_note.setText(f"Active engine: omega_factor ({omega_bin}).")
            else:
                status_note.setText(
                    "omega_factor binary not found in deps/ or PATH — downloads will automatically "
                    "fall back to DepotDownloaderMod (Legacy .NET) until built (scripts/build-omega.sh)."
                )
        else:
            status_note.setText("Active engine: DepotDownloaderMod (Legacy .NET runtime).")

    def _on_engine_changed(_idx):
        set_selected_download_engine(
            dialog.settings, dialog.download_engine_combo.currentData()
        )
        _refresh_engine_note()

    dialog.download_engine_combo.currentIndexChanged.connect(_on_engine_changed)
    _refresh_engine_note()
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

    from utils.auto_tune import get_learned_display
    ws_learned_text = get_learned_display(dialog.settings, "workshop_auto_tune_best")
    dialog.workshop_auto_tune_checkbox = create_checkbox_setting(
        f"Auto adapting limiter ({ws_learned_text})",
        "workshop_auto_max_downloads",
        True,
        dialog,
        "Automatically adjusts concurrency within the slider limit. Off = use the slider value exactly.",
        show_description=False,
    )
    ws_layout.addWidget(dialog.workshop_auto_tune_checkbox)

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

    dialog.workshop_max_dl_slider = QSlider(Qt.Orientation.Horizontal)
    dialog.workshop_max_dl_slider.setRange(1, 30)
    dialog.workshop_max_dl_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
    dialog.workshop_max_dl_slider.setTickInterval(1)
    dialog.workshop_max_dl_slider.setStyleSheet("""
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
    """ % (dialog.accent_color, dialog.accent_color))

    current_ws_max = dialog.settings.value("workshop_max_downloads", 8, type=int)
    if current_ws_max < 1 or current_ws_max > 30:
        current_ws_max = 8
    dialog.workshop_max_dl_slider.setValue(current_ws_max)

    dialog.workshop_max_dl_val_lbl = QLabel(str(current_ws_max))
    dialog.workshop_max_dl_val_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.8); font-size: 9pt; font-weight: bold; border: none; background: transparent;")
    dialog.workshop_max_dl_val_lbl.setFixedWidth(30)
    dialog.workshop_max_dl_slider.valueChanged.connect(lambda val: dialog.workshop_max_dl_val_lbl.setText(str(val)))

    ws_slider_layout = QHBoxLayout()
    ws_slider_layout.addWidget(dialog.workshop_max_dl_slider, 1)
    ws_slider_layout.addWidget(dialog.workshop_max_dl_val_lbl)

    ws_grid.addWidget(ws_max_dl_label, 0, 0)
    ws_grid.addLayout(ws_slider_layout, 0, 1)

    def _refresh_ws_labels():
        try:
            auto_on = dialog.workshop_auto_tune_checkbox.isChecked()
        except (AttributeError, RuntimeError):
            auto_on = True
        if auto_on:
            ws_max_dl_label.setText("Max Concurrent Workshop Downloads (Auto cap):")
            ws_max_dl_label.setToolTip(
                "Auto-tune is ON: concurrency adapts between items based on measured speed. The slider sets the maximum."
            )
        else:
            ws_max_dl_label.setText("Max Concurrent Workshop Downloads:")
            ws_max_dl_label.setToolTip("Set maximum concurrent workshop downloads (1-30).")

    try:
        dialog.workshop_auto_tune_checkbox.toggled.connect(lambda _c: _refresh_ws_labels())
    except (AttributeError, RuntimeError):
        pass
    _refresh_ws_labels()

    ws_cell_id_label = QLabel("Cell ID:")
    ws_cell_id_label.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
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

    def _apply_ws_disabled_state(enabled: bool):
        dialog.workshop_auto_tune_checkbox.setEnabled(enabled)
        dialog.workshop_steam_checkbox.setEnabled(enabled)
        dialog.workshop_max_dl_slider.setEnabled(enabled)
        dialog.workshop_max_dl_val_lbl.setEnabled(enabled)
        dialog.workshop_cell_id_input.setEnabled(enabled)
        tokens = get_raised_surface_tokens(
            dialog.settings.value("background_color", "#111318", type=str) or "#111318"
        )
        color = tokens["ink"] if enabled else tokens["ink_disabled"]
        ws_max_dl_label.setStyleSheet(f"color: {color}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
        ws_cell_id_label.setStyleSheet(f"color: {color}; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
        value_color = tokens["ink_faint"] if enabled else tokens["ink_subtle"]
        dialog.workshop_max_dl_val_lbl.setStyleSheet(f"color: {value_color}; font-size: 9pt; font-weight: bold; border: none; background: transparent;")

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
                _apply_ws_disabled_state(False)
                return
        dialog.settings.setValue("enable_workshop_downloader", checked)
        _apply_ws_disabled_state(checked)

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
        _apply_ws_disabled_state(False)
    else:
        ws_init_on = dialog.settings.value("enable_workshop_downloader", False, type=bool)
        _apply_ws_disabled_state(ws_init_on)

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
