import logging
import os
import socket
import subprocess
import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGroupBox,
    QLabel,
    QSpinBox,
    QPushButton,
)
from ui.dialogs.themed_message_box import ThemedMessageBox

from utils.helpers import create_checkbox_setting

logger = logging.getLogger(__name__)


def create_webui_tab(dialog) -> QWidget:
    """Create the WebUI settings tab."""
    tab = QWidget()
    layout = QVBoxLayout(tab)
    layout.setContentsMargins(15, 15, 15, 15)

    # Web Server Group
    server_group = QGroupBox("Web Server Configuration")
    server_layout = QVBoxLayout()

    dialog.remote_web_ui_checkbox = create_checkbox_setting(
        "Enable Remote Web UI",
        "enable_remote_web_ui",
        False,
        dialog,
        "Access and queue updates for your game library from a mobile browser on your local network.",
    )
    server_layout.addWidget(dialog.remote_web_ui_checkbox)

    # Port Layout
    port_layout = QHBoxLayout()
    port_label = QLabel("Web UI Port:")
    dialog.web_ui_port_spinbox = QSpinBox()
    dialog.web_ui_port_spinbox.setRange(1024, 65535)
    dialog.web_ui_port_spinbox.setValue(dialog.settings.value("web_ui_port", 8765, type=int))
    dialog.web_ui_port_spinbox.setFixedWidth(100)

    check_port_btn = QPushButton("Check Availability")
    check_port_btn.clicked.connect(lambda: check_port_availability(dialog))

    port_layout.addWidget(port_label)
    port_layout.addWidget(dialog.web_ui_port_spinbox)
    port_layout.addWidget(check_port_btn)
    port_layout.addStretch()
    server_layout.addLayout(port_layout)

    server_group.setLayout(server_layout)
    layout.addWidget(server_group)

    # Background Service Group (Linux only)
    if sys.platform != "win32":
        service_group = QGroupBox("Background Service (systemd)")
        service_layout = QVBoxLayout()

        dialog.service_status_label = QLabel("Background Service: Checking...")
        dialog.service_boot_label = QLabel("Start on Boot: Checking...")
        service_layout.addWidget(dialog.service_status_label)
        service_layout.addWidget(dialog.service_boot_label)

        # Control buttons
        control_layout = QHBoxLayout()
        dialog.start_service_btn = QPushButton("Start Service")
        dialog.start_service_btn.clicked.connect(lambda: start_service(dialog))
        dialog.stop_service_btn = QPushButton("Stop Service")
        dialog.stop_service_btn.clicked.connect(lambda: stop_service(dialog))
        control_layout.addWidget(dialog.start_service_btn)
        control_layout.addWidget(dialog.stop_service_btn)
        service_layout.addLayout(control_layout)

        # Boot buttons
        boot_layout = QHBoxLayout()
        dialog.enable_boot_btn = QPushButton("Enable on Boot")
        dialog.enable_boot_btn.clicked.connect(lambda: enable_boot(dialog))
        dialog.disable_boot_btn = QPushButton("Disable on Boot")
        dialog.disable_boot_btn.clicked.connect(lambda: disable_boot(dialog))
        boot_layout.addWidget(dialog.enable_boot_btn)
        boot_layout.addWidget(dialog.disable_boot_btn)
        service_layout.addLayout(boot_layout)

        service_group.setLayout(service_layout)
        layout.addWidget(service_group)

        dialog.service_poll_timer = QTimer(dialog)
        dialog.service_poll_timer.timeout.connect(lambda: update_service_status(dialog))
        dialog.service_poll_timer.start(2000)
        update_service_status(dialog)

    layout.addStretch()
    dialog.tab_widget.addTab(tab, "WebUI")
    return tab


def check_port_availability(dialog) -> None:
    port = dialog.web_ui_port_spinbox.value()

    is_our_running_port = False
    if dialog.main_window and hasattr(dialog.main_window, "web_server_manager"):
        if dialog.main_window.web_server_manager.is_running():
            if dialog.main_window.web_server_manager.server.port == port:
                is_our_running_port = True

    if is_our_running_port:
        ThemedMessageBox.information(
            dialog,
            "Port Check",
            f"Port {port} is currently in use by this instance of ASSella (Active)."
        )
        return

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.close()
        ThemedMessageBox.information(
            dialog,
            "Port Check",
            f"Port {port} is free and available!"
        )
    except OSError:
        ThemedMessageBox.warning(
            dialog,
            "Port Check",
            f"Port {port} is already in use by another application or the background service."
        )


def get_service_status() -> str:
    try:
        service_path = os.path.expanduser("~/.config/systemd/user/assella-testing.service")
        if not os.path.exists(service_path):
            return "not_installed"

        res = subprocess.run(
            ["systemctl", "--user", "is-active", "assella-testing.service"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        status = res.stdout.strip()
        if status == "active":
            return "running"
        else:
            return "stopped"
    except Exception as e:
        logger.error(f"Error checking service status: {e}")
        return "unknown"


def is_service_enabled() -> bool:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-enabled", "assella-testing.service"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return res.stdout.strip() == "enabled"
    except Exception:
        return False


def update_service_status(dialog) -> None:
    """Refresh the service badges without blocking the GUI thread.

    ``systemctl`` can take up to a couple of seconds, and the poll timer fires
    every 2s, so probe on a worker thread and apply the result on the main one.
    """
    if sys.platform == "win32":
        return
    if getattr(dialog, "_service_status_probe_running", False):
        return
    dialog._service_status_probe_running = True

    import threading

    from utils.main_thread import post_to_main_thread

    def _probe():
        status = get_service_status()
        enabled = is_service_enabled()
        post_to_main_thread(lambda: _apply_service_status(dialog, status, enabled))

    threading.Thread(target=_probe, daemon=True, name="webui_service_status").start()


def _apply_service_status(dialog, status: str, enabled: bool) -> None:
    from PyQt6 import sip

    dialog._service_status_probe_running = False
    if sip.isdeleted(dialog):
        return

    if status == "running":
        dialog.service_status_label.setText("Background Service: <font color='#44cc44'>Active (Running)</font>")
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(True)
    elif status == "stopped":
        dialog.service_status_label.setText("Background Service: <font color='#cc4444'>Inactive (Stopped)</font>")
        dialog.start_service_btn.setEnabled(True)
        dialog.stop_service_btn.setEnabled(False)
    elif status == "not_installed":
        dialog.service_status_label.setText("Background Service: <font color='#888888'>Not Configured / Installed</font>")
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(False)
    else:
        dialog.service_status_label.setText("Background Service: Unknown Status")
        dialog.start_service_btn.setEnabled(False)
        dialog.stop_service_btn.setEnabled(False)

    if status != "not_installed":
        dialog.enable_boot_btn.setEnabled(not enabled)
        dialog.disable_boot_btn.setEnabled(enabled)
        boot_text = "Enabled" if enabled else "Disabled"
        dialog.service_boot_label.setText(f"Start on Boot: <b>{boot_text}</b>")
    else:
        dialog.enable_boot_btn.setEnabled(False)
        dialog.disable_boot_btn.setEnabled(False)
        dialog.service_boot_label.setText("Start on Boot: N/A")

    if dialog.main_window and hasattr(dialog.main_window, "_update_web_ui_status_label"):
        dialog.main_window._update_web_ui_status_label()


def _run_service_action(action: str) -> tuple[bool, str]:
    """Worker-thread body: run one systemctl verb, return ``(ok, output)``."""
    try:
        res = subprocess.run(
            ["systemctl", "--user", action, "assella-testing.service"],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        output = ((res.stdout or "") + (res.stderr or "")).strip()
        return res.returncode == 0, output
    except Exception as e:
        return False, str(e)


def _service_action_buttons(dialog) -> list:
    return [
        btn
        for btn in (
            getattr(dialog, "start_service_btn", None),
            getattr(dialog, "stop_service_btn", None),
            getattr(dialog, "enable_boot_btn", None),
            getattr(dialog, "disable_boot_btn", None),
        )
        if btn is not None
    ]


def _set_service_buttons_enabled(dialog, enabled: bool) -> None:
    from PyQt6 import sip

    for btn in _service_action_buttons(dialog):
        if not sip.isdeleted(btn):
            btn.setEnabled(enabled)


def _start_service_action(dialog, action: str, label: str) -> None:
    """Run a systemctl button action off the GUI thread via TaskRunner.

    The buttons are disabled while the (up to 5 s) call runs, duplicate
    starts are dropped, and the result -- including a non-zero exit or an
    exception -- is reported on the GUI thread only when the dialog still
    exists. The runner is parented to the dialog, so destroying the dialog
    stops it through TaskRunner's bounded shutdown path.
    """
    from PyQt6 import sip

    if sip.isdeleted(dialog):
        return
    from utils.task_runner import TaskRunner

    runner = getattr(dialog, "_webui_service_runner", None)
    try:
        runner_gone = runner is None or sip.isdeleted(runner)
    except Exception:
        runner_gone = runner is None
    if runner_gone:
        runner = TaskRunner(dialog)
        dialog._webui_service_runner = runner
    try:
        if runner.is_running():
            return
    except RuntimeError:
        logger.debug("WebUI service runner unavailable", exc_info=True)

    _set_service_buttons_enabled(dialog, False)

    def _work():
        return _run_service_action(action)

    def _done(result):
        if sip.isdeleted(dialog):
            return
        _set_service_buttons_enabled(dialog, True)
        ok, output = (False, str(result)) if isinstance(result, Exception) else result
        if not ok:
            ThemedMessageBox.critical(
                dialog, "Service Error", f"Failed to {label}: {output or 'systemctl failed'}"
            )
            return
        update_service_status(dialog)

    def _error(error_val):
        if sip.isdeleted(dialog):
            return
        _set_service_buttons_enabled(dialog, True)
        exc = (
            error_val[1]
            if isinstance(error_val, tuple) and len(error_val) > 1
            else error_val
        )
        ThemedMessageBox.critical(dialog, "Service Error", f"Failed to {label}: {exc}")

    try:
        runner.run(_work, on_finished=_done, on_error=_error)
    except Exception as e:
        _set_service_buttons_enabled(dialog, True)
        ThemedMessageBox.critical(dialog, "Service Error", f"Failed to {label}: {e}")


def start_service(dialog) -> None:
    _start_service_action(dialog, "start", "start service")


def stop_service(dialog) -> None:
    _start_service_action(dialog, "stop", "stop service")


def enable_boot(dialog) -> None:
    _start_service_action(dialog, "enable", "enable service on boot")


def disable_boot(dialog) -> None:
    _start_service_action(dialog, "disable", "disable service on boot")
