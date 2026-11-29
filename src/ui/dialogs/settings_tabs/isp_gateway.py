"""Hubcap gateway controls shared by ASSella and Providers settings."""

import threading
from typing import Tuple

from PyQt6.QtCore import Qt, QMetaObject, Q_ARG
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from ui.widgets.modern_dropdown import ModernComboBox


def on_isp_gateway_changed(dialog, index: int) -> None:
    """Saves selected mode immediately and triggers Tor warm boot if needed."""
    if not hasattr(dialog, "isp_gateway_combo") or not dialog.isp_gateway_combo:
        return
    mode = dialog.isp_gateway_combo.currentData() or "auto"
    dialog.settings.setValue("isp_bypass_mode", mode)
    dialog.settings.setValue("isp_bypass_hubcap", True)

    if mode == "tor":
        from utils.isp_bypass import TorManager
        threading.Thread(target=TorManager.start_tor_if_needed, daemon=True).start()


def test_single_gateway(dialog, gateway_key: str, btn: QPushButton, label: str) -> None:
    """Runs an individual gateway health check in a background thread and updates button."""
    btn.setEnabled(False)
    btn.setText("Testing...")
    btn.setStyleSheet("""
        QPushButton {
            background: #3b4261;
            border: 1px solid #e0af68;
            border-radius: 6px;
            padding: 5px 8px;
            color: #e0af68;
            font-size: 8.5pt;
            font-weight: bold;
            min-height: 26px;
        }
    """)

    def _target():
        import utils.isp_bypass as isp
        if gateway_key == "direct":
            ok, status, lat = isp.test_gateway_direct()
        elif gateway_key == "doh":
            ok, status, lat = isp.test_gateway_doh()
        elif gateway_key == "tor":
            ok, status, lat = isp.test_gateway_tor()
        elif gateway_key == "wirecutter":
            ok, status, lat = isp.test_gateway_wirecutter()
        else:
            ok, status, lat = False, "Unknown", 0

        QMetaObject.invokeMethod(
            dialog,
            "_handle_gateway_test_done",
            Qt.ConnectionType.QueuedConnection,
            Q_ARG(object, (btn, label, ok, status, lat)),
        )

    threading.Thread(target=_target, daemon=True).start()


def handle_gateway_test_done(dialog, data) -> None:
    btn, label, ok, status, lat = data
    btn.setEnabled(True)
    if ok:
        btn.setText(f"{label}: OK")
        btn.setToolTip(f"{label} Gateway: {status}")
        btn.setStyleSheet("""
            QPushButton {
                background: #1b5e20;
                border: 1px solid #4caf50;
                border-radius: 6px;
                padding: 5px 8px;
                color: #a5d6a7;
                font-size: 8.5pt;
                font-weight: bold;
                min-height: 26px;
            }
            QPushButton:hover {
                background: #2e7d32;
            }
        """)
    else:
        btn.setText(f"{label}: Fail")
        btn.setToolTip(f"{label} Gateway: {status}")
        btn.setStyleSheet("""
            QPushButton {
                background: #5c1d1d;
                border: 1px solid #e53935;
                border-radius: 6px;
                padding: 5px 8px;
                color: #ef9a9a;
                font-size: 8.5pt;
                font-weight: bold;
                min-height: 26px;
            }
            QPushButton:hover {
                background: #7a2626;
            }
        """)


def create_isp_gateway_card(dialog) -> Tuple[QFrame, QVBoxLayout]:
    """Create the Hubcap Gateway configuration and health tester card."""
    gateway_card, gateway_layout = dialog._create_card_frame("Hubcap Gateway")
    gateway_layout.setSpacing(8)

    isp_row = QHBoxLayout()
    isp_row.setContentsMargins(0, 0, 0, 0)
    isp_lbl = QLabel("Hubcap Gateway Mode:")
    isp_lbl.setStyleSheet("color: #FFFFFF; font-size: 9.5pt; font-weight: 500; border: none; background: transparent;")
    isp_lbl.setToolTip("Select how ASSella routes requests to Hubcap API (Auto Smart Fallback, Direct, DoH, Wirecutter, or Tor).")
    isp_row.addWidget(isp_lbl)
    isp_row.addStretch()

    dialog.isp_gateway_combo = ModernComboBox()
    dialog.isp_gateway_combo.addItem("Auto", "auto")
    dialog.isp_gateway_combo.addItem("Direct", "direct")
    dialog.isp_gateway_combo.addItem("DoH", "doh")
    dialog.isp_gateway_combo.addItem("Tor", "tor")
    dialog.isp_gateway_combo.addItem("Wire", "wirecutter")
    dialog.isp_gateway_combo.setFixedWidth(115)

    saved_mode = dialog.settings.value("isp_bypass_mode", "auto", type=str)
    if not saved_mode:
        saved_mode = "auto"

    idx = dialog.isp_gateway_combo.findData(saved_mode)
    if idx >= 0:
        dialog.isp_gateway_combo.setCurrentIndex(idx)
    else:
        dialog.isp_gateway_combo.setCurrentIndex(0)

    dialog.isp_gateway_combo.currentIndexChanged.connect(
        lambda idx: on_isp_gateway_changed(dialog, idx)
    )
    isp_row.addWidget(dialog.isp_gateway_combo)
    gateway_layout.addLayout(isp_row)

    # 4-Button Gateway Health Tester Row
    test_bar_box = QVBoxLayout()
    test_bar_box.setSpacing(4)
    test_bar_box.setContentsMargins(0, 2, 0, 0)

    test_bar_lbl = QLabel("Gateway Health Check:")
    test_bar_lbl.setStyleSheet("color: rgba(255, 255, 255, 0.6); font-size: 8.5pt; border: none; background: transparent;")
    test_bar_box.addWidget(test_bar_lbl)

    dialog.gateway_btn_row = QHBoxLayout()
    dialog.gateway_btn_row.setSpacing(8)

    base_btn_css = """
        QPushButton {
            background: rgba(255, 255, 255, 0.08);
            border: 1px solid rgba(255, 255, 255, 0.15);
            border-radius: 6px;
            padding: 5px 8px;
            color: #e0e0e0;
            font-size: 8.5pt;
            font-weight: 500;
            min-height: 26px;
        }
        QPushButton:hover {
            background: rgba(255, 255, 255, 0.15);
            border: 1px solid rgba(255, 255, 255, 0.25);
        }
        QPushButton:disabled {
            background: rgba(255, 255, 255, 0.02);
            border: 1px solid rgba(255, 255, 255, 0.05);
            color: rgba(255, 255, 255, 0.25);
        }
    """

    dialog.test_direct_btn = QPushButton("Direct")
    dialog.test_direct_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.test_direct_btn.setStyleSheet(base_btn_css)
    dialog.test_direct_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.test_direct_btn.clicked.connect(lambda: test_single_gateway(dialog, "direct", dialog.test_direct_btn, "Direct"))
    dialog.gateway_btn_row.addWidget(dialog.test_direct_btn, 1)

    dialog.test_doh_btn = QPushButton("DoH")
    dialog.test_doh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.test_doh_btn.setStyleSheet(base_btn_css)
    dialog.test_doh_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.test_doh_btn.clicked.connect(lambda: test_single_gateway(dialog, "doh", dialog.test_doh_btn, "DoH"))
    dialog.gateway_btn_row.addWidget(dialog.test_doh_btn, 1)

    dialog.test_tor_btn = QPushButton("Tor")
    dialog.test_tor_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.test_tor_btn.setStyleSheet(base_btn_css)
    dialog.test_tor_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.test_tor_btn.clicked.connect(lambda: test_single_gateway(dialog, "tor", dialog.test_tor_btn, "Tor"))
    dialog.gateway_btn_row.addWidget(dialog.test_tor_btn, 1)

    dialog.test_wirecutter_btn = QPushButton("Wirecutter")
    dialog.test_wirecutter_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.test_wirecutter_btn.setStyleSheet(base_btn_css)
    dialog.test_wirecutter_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.test_wirecutter_btn.clicked.connect(lambda: test_single_gateway(dialog, "wirecutter", dialog.test_wirecutter_btn, "Wirecutter"))
    dialog.gateway_btn_row.addWidget(dialog.test_wirecutter_btn, 1)

    test_bar_box.addLayout(dialog.gateway_btn_row)
    gateway_layout.addLayout(test_bar_box)

    if saved_mode == "disabled":
        dialog.test_direct_btn.setEnabled(False)
        dialog.test_doh_btn.setEnabled(False)
        dialog.test_tor_btn.setEnabled(False)
        dialog.test_wirecutter_btn.setEnabled(False)

    return gateway_card, gateway_layout
