"""Shared API-key row widgets for provider and service tabs."""

from typing import Optional, Tuple

from PyQt6.QtCore import Qt, QUrl, QThread, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ui.widgets.switch_toggle import SwitchToggle

_SMALL_BTN = (
    "QPushButton { background: rgba(255,255,255,0.07); border: 1px solid rgba(255,255,255,0.15);"
    " border-radius: 6px; color: #E8E8EE; font-size: 8.5pt; font-weight: 500; padding: 4px 12px; min-height: 22px; }"
    "QPushButton:hover { background: rgba(255,255,255,0.14); border-color: rgba(255,255,255,0.28); }"
    "QPushButton:disabled { color: rgba(255,255,255,0.3); }"
)
_LINK_BTN = (
    "QPushButton {{ background: transparent; border: none; color: {accent}; font-size: 8.5pt;"
    " font-weight: 600; padding: 2px 0; text-align: left; }}"
    "QPushButton:hover {{ text-decoration: underline; }}"
)


def set_key_status(label: QLabel, text: str, kind: str = "muted") -> None:
    """Small status text next to a key field: ok | bad | warn | muted."""
    color = {"ok": "#81C784", "bad": "#E57373", "warn": "#FFB74D"}.get(kind, "rgba(255,255,255,0.5)")
    label.setText(text)
    label.setStyleSheet(f"color: {color}; font-size: 8.5pt; font-weight: 600; background: transparent;")


def create_api_key_setting(
    dialog,
    label: str,
    placeholder: str,
    setting_key: str,
    help_url: Optional[str] = None,
    help_text: Optional[str] = None,
    hubcap_sync: Optional[bool] = None,
    on_test=None,
) -> Tuple[QVBoxLayout, QLineEdit]:
    """An API key row: masked field (first 5 characters visible), Show / Paste,
    a link to get a key, an optional Test button, and (for Hubcap) AT0-M Sync.

    The key is written to QSettings as it changes. ``on_test(key, status_label,
    button)`` runs when Test is pressed.
    """
    from ui.widgets.api_key_field import ApiKeyField

    if hubcap_sync is None:
        hubcap_sync = setting_key == "morrenus_api_key"
    accent = getattr(dialog, "accent_color", "#a1c9fd")

    layout = QVBoxLayout()
    layout.setSpacing(6)

    head = QHBoxLayout()
    head.setSpacing(8)
    lbl = QLabel(label.rstrip(":"))
    lbl.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 600; border: none; background: transparent;")
    head.addWidget(lbl)
    head.addStretch(1)
    status = QLabel("")
    head.addWidget(status)
    layout.addLayout(head)

    if help_text:
        hint = QLabel(help_text)
        hint.setWordWrap(True)
        hint.setStyleSheet("color: rgba(255,255,255,0.55); font-size: 8.5pt; background: transparent;")
        layout.addWidget(hint)

    field_row = QHBoxLayout()
    field_row.setSpacing(6)
    api_key_input = ApiKeyField(placeholder=placeholder, accent=accent)
    api_key_input.setText(dialog.settings.value(setting_key, "", type=str))
    field_row.addWidget(api_key_input, 1)

    toggle_btn = QPushButton("Show")
    toggle_btn.setStyleSheet(_SMALL_BTN)
    toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    toggle_btn.clicked.connect(lambda: toggle_api_key_visibility(api_key_input, toggle_btn))
    field_row.addWidget(toggle_btn)

    paste_btn = QPushButton("Paste")
    paste_btn.setStyleSheet(_SMALL_BTN)
    paste_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    field_row.addWidget(paste_btn)
    layout.addLayout(field_row)

    foot = QHBoxLayout()
    foot.setSpacing(12)
    if help_url:
        get_key_btn = QPushButton("Get an API key \u2197")
        get_key_btn.setStyleSheet(_LINK_BTN.format(accent=accent))
        get_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        get_key_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(help_url)))
        foot.addWidget(get_key_btn)
    if on_test is not None:
        test_btn = QPushButton("Test key")
        test_btn.setStyleSheet(_SMALL_BTN)
        test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        test_btn.clicked.connect(lambda: on_test(api_key_input.key(), status, test_btn))
        foot.addWidget(test_btn)
    foot.addStretch(1)

    sync_state = {"toggle": None}
    if hubcap_sync:
        from utils.sls_lua_config import (
            generate_hubcap_timestamp,
            get_hubcap_key_conf_path,
            sync_hubcap_api_key,
        )

        is_sync_on = dialog.settings.value("atom_hubcap_sync_enabled", False, type=bool)
        atom_sync_toggle = SwitchToggle(checked=is_sync_on, active_color=accent, width=34, height=18)
        sync_state["toggle"] = atom_sync_toggle
        sync_lbl = QLabel("AT0-M Sync")
        sync_lbl.setToolTip(
            "Keep the Hubcap API key in ASSella and in katamari.conf.lua (used by the AT0-M plugins) the same; "
            "the newer one wins."
        )
        conf_exists = get_hubcap_key_conf_path().is_file()
        if not conf_exists:
            atom_sync_toggle.setEnabled(False)
            atom_sync_toggle.setReadOnly(True)
            sync_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.35); font-size: 8.5pt; font-weight: 500;")
            atom_sync_toggle.setToolTip(
                "AT0-M Sync needs katamari.conf.lua. Save the plugin settings in Settings -> AT0-M -> Advanced first."
            )
        else:
            sync_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.85); font-size: 8.5pt; font-weight: 500;")

        def _on_sync_toggled(checked: bool):
            dialog.settings.setValue("atom_hubcap_sync_enabled", checked)
            if checked:
                synced, _msg = sync_hubcap_api_key(dialog.settings)
                if synced:
                    api_key_input.setText(dialog.settings.value(setting_key, "", type=str))

        atom_sync_toggle.toggled.connect(_on_sync_toggled)
        foot.addWidget(sync_lbl)
        foot.addWidget(atom_sync_toggle)

        if is_sync_on and conf_exists:
            synced, _msg = sync_hubcap_api_key(dialog.settings)
            if synced:
                api_key_input.setText(dialog.settings.value(setting_key, "", type=str))
    layout.addLayout(foot)

    def _store(cleaned: str):
        dialog.settings.setValue(setting_key, cleaned)
        if hubcap_sync:
            dialog.settings.setValue("morrenus_api_key_timestamp", str(generate_hubcap_timestamp()))
            tog = sync_state["toggle"]
            if tog is not None and tog.isChecked() and tog.isEnabled():
                sync_hubcap_api_key(dialog.settings)
        set_key_status(status, "Saved" if cleaned else "", "ok")

    def _on_paste():
        clip_text = QApplication.clipboard().text().strip()
        if clip_text:
            api_key_input.setText(clip_text)
            _store(clip_text)

    paste_btn.clicked.connect(_on_paste)
    api_key_input.keyChanged.connect(_store)

    if not api_key_input.key():
        set_key_status(status, "Not set", "muted")

    return layout, api_key_input


def toggle_api_key_visibility(input_field: QLineEdit, toggle_btn: QPushButton) -> None:
    """Toggle API key visibility."""
    if hasattr(input_field, "setRevealed"):
        reveal = not input_field.isRevealed()
        input_field.setRevealed(reveal)
        toggle_btn.setText("Hide" if reveal else "Show")
        return
    if input_field.echoMode() == QLineEdit.EchoMode.Password:
        input_field.setEchoMode(QLineEdit.EchoMode.Normal)
        toggle_btn.setText("Hide")
    else:
        input_field.setEchoMode(QLineEdit.EchoMode.Password)
        toggle_btn.setText("Show")


class _KeyCheckThread(QThread):
    done = pyqtSignal(bool, str)

    def __init__(self, check, key, parent=None):
        super().__init__(parent)
        self._check, self._key = check, key

    def run(self):
        try:
            ok, msg = self._check(self._key)
        except Exception as e:  # pragma: no cover - defensive
            ok, msg = False, str(e)
        self.done.emit(ok, msg)
