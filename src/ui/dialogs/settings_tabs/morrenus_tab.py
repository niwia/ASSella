from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QCheckBox,
    QTabWidget,
)
from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.dialogs.settings_tabs.api_key import create_api_key_setting
from ui.dialogs.settings_tabs.isp_gateway import create_isp_gateway_card
from ui.dialogs.settings_tabs.morrenus_stats_widget import MorrenusStatsWidget


def create_morrenus_tab(dialog) -> QWidget:
    """Create the Providers settings tab with Hubcap, Ryu, LuaTools, and OpenValve."""
    tab = QWidget()
    outer_layout = QVBoxLayout(tab)
    outer_layout.setContentsMargins(12, 10, 12, 10)
    outer_layout.setSpacing(8)

    integ_subtabs = QTabWidget()
    integ_subtabs.setUsesScrollButtons(True)
    bg_color = dialog.settings.value("background_color", "#141416")
    integ_subtabs.setStyleSheet(f"""
        QTabWidget::pane {{
            border: none;
        }}
        QTabBar::tab {{
            background: {bg_color};
            color: rgba(255, 255, 255, 0.6);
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
            color: #FFFFFF;
        }}
    """)

    # ── Subtab 1: Hubcap ──
    hubcap_scroll = QScrollArea()
    hubcap_scroll.setWidgetResizable(True)
    hubcap_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    hubcap_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

    hubcap_container = QWidget()
    hubcap_layout = QVBoxLayout(hubcap_container)
    hubcap_layout.setContentsMargins(0, 8, 0, 0)
    hubcap_layout.setSpacing(12)

    # 0. Primary Manifest Provider Toggle Card
    hubcap_prov_card, hubcap_prov_layout = dialog._create_card_frame("Manifest Provider")
    hubcap_prov_layout.setSpacing(6)
    dialog.hubcap_primary_checkbox = QCheckBox("Use Hubcap as primary manifest provider")
    dialog.hubcap_primary_checkbox.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: bold;")
    hubcap_prov_desc = QLabel(
        "When enabled, Hubcap supplies manifest bundles and depot keys. "
        "Toggling this off switches to Ryu (beta) if a Ryu auth key is configured."
    )
    hubcap_prov_desc.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 8.5pt;")
    hubcap_prov_desc.setWordWrap(True)
    hubcap_prov_layout.addWidget(dialog.hubcap_primary_checkbox)
    hubcap_prov_layout.addWidget(hubcap_prov_desc)
    hubcap_layout.addWidget(hubcap_prov_card)

    # 1. API Key Card
    key_card, key_layout = dialog._create_card_frame("API Key")
    key_layout.setSpacing(8)

    morrenus_layout, dialog.api_key_input = create_api_key_setting(
        dialog,
        "Hubcap",
        "Paste your Hubcap API key",
        "morrenus_api_key",
        help_url="https://hubcapmanifest.com/",
        help_text="Used to fetch manifests and depot keys.",
    )
    key_layout.addLayout(morrenus_layout)
    hubcap_layout.addWidget(key_card)

    # 2. Hubcap Gateway & Health Check Card (moved from ASSella tab)
    gateway_card, _ = create_isp_gateway_card(dialog)
    hubcap_layout.addWidget(gateway_card)

    # 3. Stats Card
    stats_card, stats_layout = dialog._create_card_frame("Hubcap Stats")
    stats_layout.setContentsMargins(10, 8, 10, 8)

    dialog.morrenus_stats_widget = MorrenusStatsWidget()
    stats_layout.addWidget(dialog.morrenus_stats_widget)
    hubcap_layout.addWidget(stats_card)

    hubcap_layout.addStretch()
    hubcap_scroll.setWidget(hubcap_container)
    integ_subtabs.addTab(hubcap_scroll, "Hubcap")

    # ── Subtab 2: Ryu (beta) ──
    ryu_scroll = QScrollArea()
    ryu_scroll.setWidgetResizable(True)
    ryu_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    ryu_scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

    ryu_container = QWidget()
    ryu_layout = QVBoxLayout(ryu_container)
    ryu_layout.setContentsMargins(0, 8, 0, 0)
    ryu_layout.setSpacing(12)

    ryu_prov_card, ryu_prov_layout = dialog._create_card_frame("Manifest Provider")
    ryu_prov_layout.setSpacing(6)
    dialog.ryu_primary_checkbox = QCheckBox("Use Ryu (beta) as primary manifest provider")
    dialog.ryu_primary_checkbox.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: bold;")
    ryu_prov_desc = QLabel(
        "Requires a Ryu auth key below. When enabled, Hubcap is disabled as primary, "
        "Workshop Downloader is disabled, and Fetch & Download Manifest accepts AppIDs only."
    )
    ryu_prov_desc.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 8.5pt;")
    ryu_prov_desc.setWordWrap(True)
    ryu_prov_layout.addWidget(dialog.ryu_primary_checkbox)
    ryu_prov_layout.addWidget(ryu_prov_desc)
    ryu_layout.addWidget(ryu_prov_card)

    ryu_key_card, ryu_key_layout = dialog._create_card_frame("Ryu Auth Key")
    ryu_key_layout.setSpacing(8)
    ryu_key_desc = QLabel(
        'Permanent auth code from <a href="https://generator.ryuu.lol/login" style="color: #8ab4f8;">generator.ryuu.lol/login</a>. '
        "Required to enable Ryu (beta) as the primary manifest provider."
    )
    ryu_key_desc.setOpenExternalLinks(True)
    ryu_key_desc.setStyleSheet("color: rgba(255, 255, 255, 0.7); font-size: 8.5pt;")
    ryu_key_desc.setWordWrap(True)
    ryu_key_layout.addWidget(ryu_key_desc)

    ryu_key_row = QHBoxLayout()
    ryu_key_row.setSpacing(10)
    dialog.ryuu_auth_key_edit = QLineEdit()
    dialog.ryuu_auth_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
    dialog.ryuu_auth_key_edit.setPlaceholderText("Paste your Ryu auth key")
    dialog.ryuu_auth_key_edit.setText(
        str(dialog.settings.value("ryuu_auth_key", "", type=str) or "")
    )
    dialog.ryuu_auth_key_edit.setStyleSheet(
        "QLineEdit { background: rgba(255,255,255,0.06); color: #FFFFFF; border: 1px solid rgba(255,255,255,0.15);"
        " border-radius: 6px; padding: 5px 10px; font-size: 9pt; }"
    )
    ryu_key_row.addWidget(dialog.ryuu_auth_key_edit, 1)

    def _save_ryuu_key():
        dialog.settings.setValue("ryuu_auth_key", dialog.ryuu_auth_key_edit.text().strip())

    dialog.ryuu_auth_key_edit.editingFinished.connect(_save_ryuu_key)

    show_ryu_btn = QPushButton("Show")
    show_ryu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    show_ryu_btn.setStyleSheet(
        "QPushButton { background: rgba(255,255,255,0.08); border: 1px solid rgba(255,255,255,0.2);"
        " border-radius: 6px; padding: 5px 12px; color: #FFFFFF; font-size: 8.5pt; }"
    )

    def _toggle_ryu_key_vis():
        if dialog.ryuu_auth_key_edit.echoMode() == QLineEdit.EchoMode.Password:
            dialog.ryuu_auth_key_edit.setEchoMode(QLineEdit.EchoMode.Normal)
            show_ryu_btn.setText("Hide")
        else:
            dialog.ryuu_auth_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
            show_ryu_btn.setText("Show")

    show_ryu_btn.clicked.connect(_toggle_ryu_key_vis)
    ryu_key_row.addWidget(show_ryu_btn)
    ryu_key_layout.addLayout(ryu_key_row)
    ryu_layout.addWidget(ryu_key_card)

    ryu_layout.addStretch()
    ryu_scroll.setWidget(ryu_container)
    integ_subtabs.addTab(ryu_scroll, "Ryu (beta)")

    from ui.dialogs.settings_tabs.luatools_tab import create_luatools_tab
    luatools_scroll = create_luatools_tab(dialog)
    integ_subtabs.addTab(luatools_scroll, "LuaTools")

    # ── Subtab: OpenValve (Coming Soon Placeholder) ──
    openvalve_tab = QWidget()
    ov_layout = QVBoxLayout(openvalve_tab)
    ov_layout.setContentsMargins(16, 24, 16, 24)
    ov_layout.setSpacing(12)
    ov_layout.addStretch()

    ov_gif_lbl = QLabel()
    ov_gif_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    ov_gif_lbl.setStyleSheet("background: transparent; border: none;")
    from utils.paths import Paths
    from PyQt6.QtGui import QMovie
    ov_gif_path = Paths.resource("openvalve_placeholder.gif")
    if ov_gif_path.is_file():
        ov_movie = QMovie(str(ov_gif_path), parent=ov_gif_lbl)
        ov_gif_lbl.setMovie(ov_movie)
        ov_movie.start()
        dialog._openvalve_movie = ov_movie
    ov_layout.addWidget(ov_gif_lbl)

    ov_title = QLabel("OpenValve — Coming Soon")
    ov_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    ov_title.setStyleSheet("color: rgba(255, 255, 255, 0.75); font-size: 10pt; font-weight: 600; background: transparent;")
    ov_layout.addWidget(ov_title)
    ov_layout.addStretch()

    integ_subtabs.addTab(openvalve_tab, "OpenValve")

    def _on_integ_subtab_changed(idx: int) -> None:
        if integ_subtabs.tabText(idx) == "LuaTools":
            if hasattr(dialog, "update_luatools_ui_status"):
                dialog.update_luatools_ui_status(validate=True)

    integ_subtabs.currentChanged.connect(_on_integ_subtab_changed)

    def _sync_workshop_gate(unsupported: bool, persist: bool) -> None:
        ws_chk = getattr(dialog, "enable_workshop_downloader_checkbox", None)
        if ws_chk is not None:
            if unsupported:
                ws_chk.blockSignals(True)
                ws_chk.setChecked(False)
                ws_chk.blockSignals(False)
                ws_chk.setEnabled(False)
                ws_chk.setToolTip(
                    "Workshop Downloader is disabled when the primary provider "
                    "does not support Workshop content."
                )
            else:
                ws_chk.setEnabled(True)
                ws_chk.setToolTip("")
        if unsupported and persist:
            dialog.settings.setValue("enable_workshop_downloader", False)

    from core.manifest_provider import (
        get_provider,
        get_provider_selection,
        set_active_provider,
    )
    from core.providers import Capability

    selection = get_provider_selection(dialog.settings)
    curr_prov = selection.provider_id
    active_provider_holder = {"current": curr_prov}

    def _set_active_provider(provider: str, *, persist: bool) -> None:
        if persist and provider != active_provider_holder["current"]:
            set_active_provider(provider, dialog.settings)
        active_provider_holder["current"] = provider
        dialog.hubcap_primary_checkbox.blockSignals(True)
        dialog.ryu_primary_checkbox.blockSignals(True)
        if hasattr(dialog, "luatools_primary_checkbox") and dialog.luatools_primary_checkbox:
            dialog.luatools_primary_checkbox.blockSignals(True)

        dialog.hubcap_primary_checkbox.setChecked(provider == "hubcap")
        dialog.ryu_primary_checkbox.setChecked(provider == "ryuu")
        if hasattr(dialog, "luatools_primary_checkbox") and dialog.luatools_primary_checkbox:
            dialog.luatools_primary_checkbox.setChecked(provider == "luatools")

        dialog.hubcap_primary_checkbox.blockSignals(False)
        dialog.ryu_primary_checkbox.blockSignals(False)
        if hasattr(dialog, "luatools_primary_checkbox") and dialog.luatools_primary_checkbox:
            dialog.luatools_primary_checkbox.blockSignals(False)

        provider_adapter = get_provider(provider)
        supports_workshop = bool(
            provider_adapter is not None
            and provider_adapter.supports(Capability.WORKSHOP)
        )
        _sync_workshop_gate(not supports_workshop, persist=persist)

    _set_active_provider(curr_prov, persist=False)
    if selection.reason:
        _provider_checkbox = {
            "hubcap": dialog.hubcap_primary_checkbox,
            "ryuu": dialog.ryu_primary_checkbox,
            "luatools": getattr(dialog, "luatools_primary_checkbox", None),
        }.get(curr_prov)
        if _provider_checkbox is not None:
            _provider_checkbox.setToolTip(selection.reason)

    def _on_hubcap_primary_toggled(checked: bool) -> None:
        prev = active_provider_holder["current"]
        if checked:
            _set_active_provider("hubcap", persist=True)
        else:
            _set_active_provider(prev, persist=True)

    def _on_ryu_primary_toggled(checked: bool) -> None:
        prev = active_provider_holder["current"]
        if checked:
            if not dialog.ryuu_auth_key_edit.text().strip():
                ThemedMessageBox.warning(
                    dialog,
                    "Ryu Auth Key Required",
                    "Please enter your Ryu auth key first before enabling Ryu (beta) as the primary provider.",
                )
                _set_active_provider(prev, persist=True)
            else:
                _set_active_provider("ryuu", persist=True)
        else:
            _set_active_provider(prev, persist=True)

    def _on_luatools_primary_toggled(checked: bool) -> None:
        prev = active_provider_holder["current"]
        if checked:
            from core.lua_tools_api import LuaToolsAPI
            if not LuaToolsAPI.is_authenticated():
                ThemedMessageBox.warning(
                    dialog,
                    "LuaTools Login Required",
                    "Please log in to lua.tools in the LuaTools tab first before enabling LuaTools as the primary provider.",
                )
                _set_active_provider(prev, persist=True)
            else:
                _set_active_provider("luatools", persist=True)
        else:
            _set_active_provider(prev, persist=True)

    dialog.hubcap_primary_checkbox.toggled.connect(_on_hubcap_primary_toggled)
    dialog.ryu_primary_checkbox.toggled.connect(_on_ryu_primary_toggled)
    if hasattr(dialog, "luatools_primary_checkbox") and dialog.luatools_primary_checkbox:
        dialog.luatools_primary_checkbox.toggled.connect(_on_luatools_primary_toggled)

    outer_layout.addWidget(integ_subtabs)

    # Connect tab change for lazy loading stats
    dialog.morrenus_tab_initialized = False

    dialog.tab_widget.addTab(tab, "Providers")
    return tab
