"""Services settings: SteamDB scraping and SteamGridDB artwork."""

import logging

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.settings_tabs.api_key import _KeyCheckThread, create_api_key_setting, set_key_status
from ui.widgets.modern_dropdown import ModernComboBox
from ui.widgets.switch_toggle import SwitchToggle

logger = logging.getLogger(__name__)


def create_steamdb_section(dialog) -> QWidget:
    """SteamDB status and Byparr controls, without owning a scroll area."""
    section = QWidget()
    layout = QVBoxLayout(section)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    from core.steamdb_scraper import ByparrManager

    byparr_card, byparr_layout = dialog._create_card_frame("SteamDB / Cloudflare Solver (Byparr)")
    byparr_layout.setContentsMargins(10, 8, 10, 10)
    byparr_layout.setSpacing(8)

    byparr_desc = QLabel(
        "Bypasses Cloudflare Turnstile protection on SteamDB to discover build history, "
        "patch metadata, and depot manifests."
    )
    byparr_desc.setWordWrap(True)
    byparr_desc.setStyleSheet("color: rgba(255, 255, 255, 0.65); font-size: 8.5pt; line-height: 1.3;")
    byparr_layout.addWidget(byparr_desc)

    status_row = QHBoxLayout()
    status_row.setSpacing(8)
    status_tag = QLabel("Status:")
    status_tag.setStyleSheet("color: rgba(255, 255, 255, 0.7); font-size: 8.5pt; font-weight: 600;")
    status_row.addWidget(status_tag)

    byparr_status_badge = QLabel("")
    status_row.addWidget(byparr_status_badge)
    status_row.addStretch()
    byparr_layout.addLayout(status_row)

    byparr_btn_row = QHBoxLayout()
    byparr_btn_row.setSpacing(8)

    btn_toggle_local = QPushButton("Enable Byparr")
    btn_toggle_local.setCursor(Qt.CursorShape.PointingHandCursor)
    btn_toggle_local.setStyleSheet("""
        QPushButton {
            background-color: rgba(255, 255, 255, 0.08);
            border: 1px solid rgba(255, 255, 255, 0.18);
            border-radius: 6px;
            color: #FFFFFF;
            font-size: 8.5pt;
            font-weight: 500;
            padding: 6px 14px;
        }
        QPushButton:hover {
            background-color: rgba(255, 255, 255, 0.16);
            border-color: rgba(255, 255, 255, 0.3);
        }
    """)

    btn_configure_custom = QPushButton("Configure Custom Bypasser")
    btn_configure_custom.setCursor(Qt.CursorShape.PointingHandCursor)
    btn_configure_custom.setStyleSheet("""
        QPushButton {
            background-color: rgba(255, 255, 255, 0.08);
            border: 1px solid rgba(255, 255, 255, 0.18);
            border-radius: 6px;
            color: #FFFFFF;
            font-size: 8.5pt;
            font-weight: 500;
            padding: 6px 14px;
        }
        QPushButton:hover {
            background-color: rgba(255, 255, 255, 0.16);
            border-color: rgba(255, 255, 255, 0.3);
        }
    """)

    _byparr_ui_gen = 0

    def _apply_byparr_badge(kind, url, running):
        if kind == "custom":
            stat_text = "Online" if running else "Configured"
            color = "#81C784" if running else "#FFB74D"
            byparr_status_badge.setText(f"Custom Bypasser ({stat_text}: {url})")
            byparr_status_badge.setStyleSheet(f"color: {color}; font-size: 8.5pt; font-weight: bold;")
            btn_toggle_local.setText("Enable Byparr")
        else:  # local managed
            stat_text = "Online" if running else "Ready on Demand"
            byparr_status_badge.setText(f"Local Managed ({stat_text})")
            byparr_status_badge.setStyleSheet("color: #81C784; font-size: 8.5pt; font-weight: bold;")
            btn_toggle_local.setText("Disable Byparr")

    def _probe_byparr_running(kind, url):
        # is_running() opens a TCP socket; probe off the GUI thread.
        nonlocal _byparr_ui_gen
        _byparr_ui_gen += 1
        gen = _byparr_ui_gen

        import threading

        from utils.main_thread import post_to_main_thread

        def _worker():
            try:
                running = bool(ByparrManager.is_running())
            except Exception as e:
                logger.debug(f"[ByparrConfig] is_running probe failed: {e}")
                running = False

            def _apply():
                if gen != _byparr_ui_gen:
                    return
                try:
                    from PyQt6 import sip

                    if sip.isdeleted(dialog):
                        return
                except Exception as e:
                    logger.debug(f"[ByparrConfig] sip.isdeleted check skipped: {e}")
                _apply_byparr_badge(kind, url, running)

            post_to_main_thread(_apply)

        threading.Thread(target=_worker, daemon=True, name="byparr_is_running_probe").start()

    def _update_byparr_ui():
        if ByparrManager.is_custom_service():
            _probe_byparr_running("custom", ByparrManager.get_service_url())
        elif ByparrManager.find_byparr_dir():
            if ByparrManager.is_local_enabled():
                _probe_byparr_running("local", "")
            else:
                byparr_status_badge.setText("Local Managed (Disabled)")
                byparr_status_badge.setStyleSheet("color: rgba(255, 255, 255, 0.45); font-size: 8.5pt; font-weight: bold;")
                btn_toggle_local.setText("Enable Byparr")
        else:
            byparr_status_badge.setText("Not Configured / Missing")
            byparr_status_badge.setStyleSheet("color: #FFB74D; font-size: 8.5pt; font-weight: bold;")
            btn_toggle_local.setText("Enable Byparr")

    def _on_toggle_local():
        if not ByparrManager.find_byparr_dir():
            # Not deployed -> launch setup script
            try:
                from managers.cli_manager import open_cli_terminal
                dialog.settings.setValue("byparr_enabled", True)
                dialog.settings.setValue("disable_steamdb_scraping", False)
                open_cli_terminal(
                    "curl -sSL https://raw.githubusercontent.com/niwia/ASSella/beta/scripts/setup_byparr.sh | bash; "
                    "echo ''; echo 'Setup finished. Press Enter to close...'; read _"
                )
            except Exception as _ex:
                logger.warning(f"Could not launch local byparr setup: {_ex}")
        else:
            if ByparrManager.is_local_enabled():
                # Currently enabled -> disable it and stop process
                dialog.settings.setValue("byparr_enabled", False)
                ByparrManager.stop()
                logger.info("[ByparrConfig] Local Byparr disabled and stopped.")
            else:
                # Currently disabled -> enable it (mutual exclusion: clears custom URL)
                dialog.settings.setValue("byparr_url", "")
                dialog.settings.setValue("byparr_auth_header", "")
                dialog.settings.setValue("byparr_enabled", True)
                dialog.settings.setValue("disable_steamdb_scraping", False)
                logger.info("[ByparrConfig] Local Byparr enabled (custom URL cleared).")
                import threading
                threading.Thread(target=ByparrManager.ensure_running, daemon=True).start()

        _update_byparr_ui()
        if hasattr(dialog, "main_window") and hasattr(dialog.main_window, "check_steamdb_status"):
            dialog.main_window.check_steamdb_status()

    def _on_configure_custom():
        from ui.dialogs.custom_byparr_dialog import CustomByparrDialog
        dlg = CustomByparrDialog(dialog, accent_color=dialog.accent_color)
        if dlg.exec():
            _update_byparr_ui()
            if hasattr(dialog, "main_window") and hasattr(dialog.main_window, "check_steamdb_status"):
                dialog.main_window.check_steamdb_status()

    btn_toggle_local.clicked.connect(_on_toggle_local)
    btn_configure_custom.clicked.connect(_on_configure_custom)

    byparr_btn_row.addWidget(btn_toggle_local)
    byparr_btn_row.addWidget(btn_configure_custom)
    byparr_btn_row.addStretch()
    byparr_layout.addLayout(byparr_btn_row)

    _update_byparr_ui()
    layout.addWidget(byparr_card)
    return section


def create_steamgriddb_section(dialog) -> QWidget:
    """SteamGridDB key and artwork preferences, without owning a scroll area."""
    from utils import steamgriddb as sgdb

    section = QWidget()
    layout = QVBoxLayout(section)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    card, card_lay = dialog._create_card_frame("SteamGridDB")
    card_lay.setSpacing(8)

    def _test(key, status, btn):
        set_key_status(status, "Checking...", "muted")
        btn.setEnabled(False)
        thread = _KeyCheckThread(sgdb.check_key, key, dialog)

        def _done(ok, msg):
            set_key_status(status, msg, "ok" if ok else "bad")
            btn.setEnabled(True)
            thread.deleteLater()

        thread.done.connect(_done)
        dialog._sgdb_check_thread = thread
        thread.start()

    key_layout, dialog.sgdb_key_input = create_api_key_setting(
        dialog,
        "API key",
        "Paste your SteamGridDB API key",
        sgdb.SETTING_KEY,
        help_url=sgdb.KEY_URL,
        help_text="Free with a SteamGridDB account (Profile -> Preferences -> API). "
                  "Community artwork for grids, heroes, logos and icons.",
        hubcap_sync=False,
        on_test=_test,
    )
    card_lay.addLayout(key_layout)

    sep = QFrame()
    sep.setFixedHeight(1)
    sep.setStyleSheet("background: rgba(255,255,255,0.08); border: none;")
    card_lay.addWidget(sep)

    pref_title = QLabel("Artwork preferences")
    pref_title.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 600; background: transparent;")
    card_lay.addWidget(pref_title)

    style_row = QHBoxLayout()
    style_lbl = QLabel("Grid style")
    style_lbl.setStyleSheet("color: rgba(255,255,255,0.85); font-size: 9pt; background: transparent;")
    style_row.addWidget(style_lbl)
    style_row.addStretch(1)
    style_combo = ModernComboBox()
    for value, text in sgdb.STYLES:
        style_combo.addItem(text, value)
    style_combo.setFixedWidth(150)
    idx = style_combo.findData(dialog.settings.value(sgdb.SETTING_STYLE, "any", type=str))
    style_combo.setCurrentIndex(idx if idx >= 0 else 0)
    style_combo.currentIndexChanged.connect(
        lambda _i: dialog.settings.setValue(sgdb.SETTING_STYLE, style_combo.currentData()))
    style_row.addWidget(style_combo)
    card_lay.addLayout(style_row)

    for setting, text, tip in (
        (sgdb.SETTING_FETCH_LOGOS, "Fetch game title graphics (Logos)",
         "On: lazy-loads official transparent title logos from SteamGridDB inside Game Details."),
        (sgdb.SETTING_NSFW, "Allow NSFW artwork", "Off: adult artwork is filtered out."),
        (sgdb.SETTING_HUMOR, "Allow humor artwork", "Off: joke / meme artwork is filtered out."),
    ):
        row = QHBoxLayout()
        lbl = QLabel(text)
        lbl.setToolTip(tip)
        lbl.setStyleSheet("color: rgba(255,255,255,0.85); font-size: 9pt; background: transparent;")
        row.addWidget(lbl)
        row.addStretch(1)
        tog = SwitchToggle(checked=dialog.settings.value(setting, False, type=bool),
                           active_color=dialog.accent_color, width=34, height=18)
        tog.toggled.connect(lambda checked, k=setting: dialog.settings.setValue(k, checked))
        row.addWidget(tog)
        card_lay.addLayout(row)

    note = QLabel("SteamGridDB provides community cover art, hero banners, and game logos for installed titles.")
    note.setWordWrap(True)
    note.setStyleSheet("color: rgba(255,255,255,0.45); font-size: 8pt; background: transparent;")
    card_lay.addWidget(note)

    layout.addWidget(card)
    return section


def create_services_tab(dialog) -> QWidget:
    """Create one scrollable Services page for SteamDB and SteamGridDB."""
    tab = QWidget()
    outer_layout = QVBoxLayout(tab)
    outer_layout.setContentsMargins(12, 10, 12, 10)
    outer_layout.setSpacing(8)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

    container = QWidget()
    layout = QVBoxLayout(container)
    layout.setContentsMargins(0, 8, 0, 0)
    layout.setSpacing(16)
    layout.addWidget(create_steamdb_section(dialog))
    layout.addWidget(create_steamgriddb_section(dialog))
    layout.addStretch(1)

    scroll.setWidget(container)
    outer_layout.addWidget(scroll)

    dialog.tab_widget.addTab(tab, "Services")
    return tab
