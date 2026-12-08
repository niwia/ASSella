"""
platform_mismatch_dialog.py
===========================
Dialog displayed when a game has native Linux depots in Steam PICS,
but only Windows depots and keys are available in the package source.

It is purely informational: it tells the user that the package only ships
Windows depots, so they must select a compatibility tool (Proton) for the
game in Steam before playing. ASSella deliberately does NOT edit Steam's
config.vdf or restart Steam here.

Gives the user three clear choices:
  1. Proceed: acknowledge the notice and continue with the handoff. Nothing
     is configured by ASSella; the user picks the compatibility tool in Steam.
  2. Download via ASSella: switches to ASSella's built-in DepotDownloader
     to download Windows depots directly without modifying Steam.
  3. Cancel: abort the operation.

Strictly NO emojis used anywhere.
"""

import logging
from typing import Any, Dict, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QDialog,
    QGridLayout,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QFrame,
    QSizePolicy,
    QWidget,
)

from ui.dialogs.themed_dialog import install_themed_frame
from utils.settings import get_settings
from utils.color_utils import get_best_foreground_color

logger = logging.getLogger(__name__)

ACTION_CANCEL = 0
ACTION_PROCEED = 1
ACTION_ASSELLA_DOWNLOAD = 2


class PlatformMismatchDialog(QDialog):
    """
    Theme-aware, frameless dialog warning the user of a platform mismatch
    before Steam client handoff.
    """

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        details: Optional[Dict[str, Any]] = None,
        accent_color: str = "#6c5ce7",
    ):
        super().__init__(parent)
        self.details = details or {}
        self.app_id = str(self.details.get("appid", ""))
        self.game_name = self.details.get("game_name", f"App {self.app_id}")
        self.linux_depots = self.details.get("linux_depots", [])
        self.windows_depots = self.details.get("windows_depots", [])
        self.preferred_tool = self.details.get("preferred_tool", "proton_experimental")

        self.settings = get_settings()
        self.accent_color = accent_color or self.settings.value("accent_color", "#6c5ce7")
        self.background_color = self.settings.value("background_color", "#111318")

        self._action = ACTION_CANCEL

        self.setWindowTitle("Platform Mismatch Detected")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setMinimumWidth(460)
        self.setMaximumWidth(560)
        self.setMaximumHeight(680)

        self._init_ui()
        self.adjustSize()

    def _init_ui(self):
        body_lay = install_themed_frame(
            self,
            "Platform Mismatch Detected",
            can_minimize=False,
            can_maximize=False,
            use_power_close=True,
            margins=(22, 16, 22, 18),
            spacing=12,
        )

        # Main Title
        title_lbl = QLabel("Platform Compatibility Mismatch")
        title_lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        title_lbl.setStyleSheet(
            "font-size: 11.5pt; font-weight: bold; color: rgba(255, 255, 255, 0.95); border: none; background: transparent;"
        )
        body_lay.addWidget(title_lbl)

        # Description
        desc_lbl = QLabel(
            "This package only contains the Windows files of the game. Steam on Linux "
            "cannot play them until you select a compatibility tool (Proton) for it.\n\n"
            "When you proceed, ASSella adds the game to Steam without auto-starting the download "
            "so Steam does not fail on the missing Linux depot. Open the game's Properties in Steam, "
            "go to Compatibility, enable forcing a specific Steam Play compatibility tool, and then "
            "install. ASSella does not change this for you."
        )
        desc_lbl.setWordWrap(True)
        desc_lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        desc_lbl.setStyleSheet(
            "font-size: 9pt; color: rgba(255, 255, 255, 0.78); line-height: 140%; border: none; background: transparent;"
        )
        body_lay.addWidget(desc_lbl)

        # Detail Box
        info_frame = QFrame()
        info_frame.setObjectName("mismatchInfoFrame")
        info_frame.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        info_frame.setStyleSheet("""
            QFrame#mismatchInfoFrame {
                background-color: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 8px;
            }
            QLabel {
                border: none;
                background: transparent;
            }
        """)
        info_grid = QGridLayout(info_frame)
        info_grid.setContentsMargins(14, 12, 14, 12)
        info_grid.setHorizontalSpacing(12)
        info_grid.setVerticalSpacing(7)
        info_grid.setColumnStretch(1, 1)

        linux_depots_str = ", ".join(self.linux_depots) if self.linux_depots else "None"
        win_depots_str = ", ".join(self.windows_depots) if self.windows_depots else "None"

        def _add_row(row_idx: int, label: str, value: str):
            lbl_key = QLabel(label)
            lbl_key.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            lbl_key.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            lbl_key.setStyleSheet(
                "border: none; background: transparent; font-size: 8.5pt; font-weight: bold; color: rgba(255, 255, 255, 0.58);"
            )
            lbl_val = QLabel(value)
            lbl_val.setWordWrap(True)
            lbl_val.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            lbl_val.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
            lbl_val.setStyleSheet(
                "border: none; background: transparent; font-size: 8.5pt; color: rgba(255, 255, 255, 0.92);"
            )
            info_grid.addWidget(lbl_key, row_idx, 0)
            info_grid.addWidget(lbl_val, row_idx, 1)

        _add_row(0, "Game:", f"{self.game_name} ({self.app_id})")
        _add_row(1, "Native Steam Depots (Linux):", linux_depots_str)
        _add_row(2, "Available Depots (Windows):", win_depots_str)

        body_lay.addWidget(info_frame)

        # Buttons layout
        btn_lay = QVBoxLayout()
        btn_lay.setContentsMargins(0, 4, 0, 0)
        btn_lay.setSpacing(8)

        # Accent color calculations
        c = QColor(self.accent_color)
        if not c.isValid():
            c = QColor("#6c5ce7")
        fg = get_best_foreground_color(c)

        # Option A: Proceed
        self.btn_proceed = QPushButton("Proceed")
        self.btn_proceed.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_proceed.setFixedHeight(38)
        self.btn_proceed.setStyleSheet(f"""
            QPushButton {{
                background-color: {self.accent_color};
                color: {fg};
                border: none;
                border-radius: 6px;
                font-weight: bold;
                font-size: 9pt;
                padding: 4px 16px;
            }}
            QPushButton:hover {{
                background-color: rgba({c.red()}, {c.green()}, {c.blue()}, 0.85);
            }}
            QPushButton:pressed {{
                background-color: rgba({c.red()}, {c.green()}, {c.blue()}, 0.70);
            }}
        """)
        self.btn_proceed.clicked.connect(self._on_proceed)
        btn_lay.addWidget(self.btn_proceed)

        # Option B: Download via ASSella
        self.btn_assella = QPushButton("Download via ASSella")
        self.btn_assella.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_assella.setFixedHeight(36)
        self.btn_assella.setStyleSheet("""
            QPushButton {
                background-color: rgba(255, 255, 255, 0.08);
                color: rgba(255, 255, 255, 0.95);
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 6px;
                font-weight: 500;
                font-size: 9pt;
                padding: 4px 16px;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.14);
                border-color: rgba(255, 255, 255, 0.24);
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 0.06);
            }
        """)
        self.btn_assella.clicked.connect(self._on_assella)
        btn_lay.addWidget(self.btn_assella)

        # Option C: Cancel
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.setFixedHeight(32)
        self.btn_cancel.setStyleSheet("""
            QPushButton {
                background-color: transparent;
                color: rgba(255, 255, 255, 0.65);
                border: none;
                border-radius: 6px;
                font-size: 8.5pt;
                padding: 4px 16px;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.06);
                color: rgba(255, 255, 255, 0.90);
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 0.03);
            }
        """)
        self.btn_cancel.clicked.connect(self.reject)
        btn_lay.addWidget(self.btn_cancel)

        body_lay.addLayout(btn_lay)

    def _on_proceed(self):
        self._action = ACTION_PROCEED
        self.accept()

    def _on_assella(self):
        self._action = ACTION_ASSELLA_DOWNLOAD
        self.accept()

    def get_action(self) -> int:
        return self._action
