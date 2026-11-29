"""Lazy facade for settings tabs.

Importing this package must stay cheap: ``settings.SettingsDialog`` imports it
at module load, and loading every tab module added hundreds of milliseconds to
the cold Settings open. Names are resolved from their owning module on first
access, so existing ``settings_tabs.<name>`` callers keep working.
"""

from __future__ import annotations

from importlib import import_module

_MODULE_EXPORTS = {
    "ui.dialogs.settings_tabs.morrenus_stats_widget": (
        "MorrenusStatsWidget",
    ),
    "ui.dialogs.settings_tabs.windows_depot_warning": (
        "WindowsDepotWarningDialog",
    ),
    "ui.dialogs.settings_tabs.morrenus_tab": (
        "create_morrenus_tab",
    ),
    "ui.dialogs.settings_tabs.api_key": (
        "create_api_key_setting",
        "toggle_api_key_visibility",
    ),
    "ui.dialogs.settings_tabs.services_tab": (
        "create_services_tab",
    ),
    "ui.dialogs.settings_tabs.isp_gateway": (
        "test_single_gateway",
        "handle_gateway_test_done",
        "on_isp_gateway_changed",
        "create_isp_gateway_card",
    ),
    "ui.dialogs.settings_tabs.assela_tab": (
        "create_assela_tab",
        "uninstall_assela",
    ),
    "ui.dialogs.settings_tabs.downloads_tab": (
        "create_downloads_tab",
    ),
    "ui.dialogs.settings_tabs.advanced_tab": (
        "create_advanced_tab",
        "goldberg_checked_warning",
        "goldberg_checked_warning_from_mode",
        "goldberg_warning_box",
        "on_experimental_acf_toggled",
        "steamless_unchecked_warning",
    ),
    "ui.dialogs.settings_tabs.stealth_tab": (
        "create_stealth_tab",
        "create_stealth_subtab",
    ),
    "ui.dialogs.settings_tabs.health_tab": (
        "HealthStatusTile",
        "create_health_tab",
        "refresh_health_tab_status",
        "handle_sls_version_check_done",
        "on_sls_bin_tile_clicked",
        "on_sls_version_tile_clicked",
        "on_rec_setting_toggled",
        "update_rec_score_badge",
        "apply_health_recommended_settings",
        "run_assfixer_check",
        "handle_assfixer_check_done",
        "run_assfixer_repair",
        "handle_assfixer_repair_done",
        "run_assfixer_restore",
        "on_h3adcrab_clicked",
        "on_r3set_crab_clicked",
    ),
    "ui.dialogs.settings_tabs.tools_tab": (
        "create_tools_tab",
        "add_tool_button",
        "run_schema_grabber_manually",
        "launch_terminal_command",
        "run_steamless_manually",
        "run_steamless_aio_manually",
        "browse_aio_script",
        "update_achievements_button_state",
        "update_asshead_status_ui",
        "open_sls_config",
        "restore_sls_backup",
        "run_asshead_fixer",
        "run_denuvo_sync",
        "on_denuvo_sync_finished",
    ),
    "ui.dialogs.settings_tabs.style_tab": (
        "create_style_tab",
        "choose_accent_color",
        "reset_accent_color",
        "choose_bg_color",
        "reset_bg_color",
        "on_preset_changed",
        "is_too_dark",
        "is_too_close",
        "show_color_warning",
        "choose_font",
        "reset_font",
        "update_font_button_text",
        "on_titlebar_position_changed",
        "save_style_settings",
        "on_origins_toggled",
        "fade_origins_opacity",
        "paint_origins_overlay",
    ),
    "ui.dialogs.settings_tabs.webui_tab": (
        "create_webui_tab",
        "check_port_availability",
        "get_service_status",
        "is_service_enabled",
        "start_service",
        "stop_service",
        "enable_boot",
        "disable_boot",
        "update_service_status",
    ),
    "ui.dialogs.settings_tabs.at0m_tab": (
        "create_at0m_tab",
        "create_vapor_tab",
    ),
    "ui.dialogs.settings_tabs.plugins_tab": (
        "create_plugins_tab",
    ),
    "ui.dialogs.settings_tabs.mrc_settings_tab": (
        "create_mrc_settings_tab",
    ),
    "ui.dialogs.settings_tabs.luatools_tab": (
        "create_luatools_tab",
    ),
}

_EXPORTS = {
    name: (module_name, name)
    for module_name, names in _MODULE_EXPORTS.items()
    for name in names
}

__all__ = list(_EXPORTS)


def __getattr__(name: str):
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(list(globals()) + __all__)
