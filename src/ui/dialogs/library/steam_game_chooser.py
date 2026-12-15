"""Themed action popup for a game owned by Steam (Game Library -> Steam -> Games).

A single click on a Steam-tab row is the same gesture as every other library
tab: it opens the game's actions. Game Details is one of the destinations, not
a hidden double-click side effect, so an unmanaged Steam installation cannot
reach ACCELA-only actions just by being looked at.

The DLC entry point deliberately calls back into the library's normal DLC
flow (discovery -> DepotSelectionDialog with the DLC-only guard -> manifest
provider) instead of duplicating that logic here.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
)

from ui.dialogs.themed_dialog import install_themed_frame

MUTED = "rgba(255, 255, 255, 0.55)"

CHOICE_DETAILS = "details"
CHOICE_DLC = "dlc"
CHOICE_STORE = "store"
CHOICE_STEAMDB = "steamdb"
CHOICE_FOLDER = "folder"
CHOICE_MOVE = "move"


class SteamGameChooserDialog(QDialog):
    """Ask where a Steam-tab game should open; returns one of the CHOICE_* values."""

    def __init__(
        self,
        parent,
        game_data: Dict[str, Any],
        *,
        accent_color: str = "#a1c9fd",
        install_path: str = "",
        is_dlc_only: bool = False,
        managed_by: str = "",
    ):
        super().__init__(parent)
        self.game_data = dict(game_data or {})
        self.appid = str(self.game_data.get("appid") or self.game_data.get("app_id") or "").strip()
        self.accent_color = accent_color or "#a1c9fd"
        self.install_path = str(install_path or "").strip()
        self.is_dlc_only = bool(is_dlc_only)
        self.managed_by = str(managed_by or "").strip()
        self.choice: Optional[str] = None
        self.buttons: Dict[str, QPushButton] = {}

        self.setWindowTitle(f"{self.game_data.get('game_name') or 'Game'} — Options")
        self.setModal(True)
        self.setMinimumWidth(430)

        try:
            c = QColor(self.accent_color)
            if not c.isValid():
                raise ValueError
            self._r, self._g, self._b = c.red(), c.green(), c.blue()
        except Exception:
            self._r, self._g, self._b = 161, 201, 253

        self._init_ui()

    # ── Construction ────────────────────────────────────────────────
    def _init_ui(self) -> None:
        body = install_themed_frame(
            self, title=self.windowTitle(), margins=(18, 14, 18, 16), spacing=12
        )

        title = QLabel(self.game_data.get("game_name") or "Game")
        title.setWordWrap(True)
        title.setStyleSheet(
            "color: #FFFFFF; font-size: 13pt; font-weight: 700; background: transparent;"
        )
        body.addWidget(title)

        sub_parts = []
        if self.appid:
            sub_parts.append(f"AppID: {self.appid}")
        sub_parts.append("Steam Library")
        if self.managed_by:
            sub_parts.append(self.managed_by)
        sub = QLabel(" • ".join(sub_parts))
        sub.setStyleSheet(f"color: {MUTED}; font-size: 8.5pt; background: transparent;")
        body.addWidget(sub)

        prompt = QLabel("Steam manages this game. Choose what to open:")
        prompt.setWordWrap(True)
        prompt.setStyleSheet(
            "color: rgba(255, 255, 255, 0.85); font-size: 9.5pt; background: transparent;"
        )
        body.addWidget(prompt)

        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)

        details_btn = self._action_button(
            "Game Details",
            "Open ASSella's Game Details page (read-only for unmanaged Steam games).",
            lambda: self._choose(CHOICE_DETAILS),
            primary=True,
        )
        self.buttons[CHOICE_DETAILS] = details_btn
        grid.addWidget(details_btn, 0, 0)

        dlc_label = "Manage DLCs" if self.is_dlc_only else "Download DLCs"
        dlc_btn = self._action_button(
            dlc_label,
            "Discover this game's DLC depots and open Depot Selection in DLC-Only mode.",
            lambda: self._choose(CHOICE_DLC),
            primary=True,
        )
        self.buttons[CHOICE_DLC] = dlc_btn
        grid.addWidget(dlc_btn, 0, 1)

        store_btn = self._action_button(
            "Steam Store",
            "Open this game's store page in your browser.",
            lambda: self._choose(CHOICE_STORE),
        )
        self.buttons[CHOICE_STORE] = store_btn
        grid.addWidget(store_btn, 1, 0)

        steamdb_btn = self._action_button(
            "SteamDB",
            "Open this game's SteamDB page in your browser.",
            lambda: self._choose(CHOICE_STEAMDB),
        )
        self.buttons[CHOICE_STEAMDB] = steamdb_btn
        grid.addWidget(steamdb_btn, 1, 1)

        next_row = 2
        if self.install_path and os.path.isdir(self.install_path):
            folder_btn = self._action_button(
                "Open Install Folder",
                self.install_path,
                lambda: self._choose(CHOICE_FOLDER),
            )
            self.buttons[CHOICE_FOLDER] = folder_btn
            grid.addWidget(folder_btn, next_row, 0, 1, 2)
            next_row += 1

        if self.managed_by:
            move_label = "Move to ASSella" if "AT0-M" in self.managed_by else "Move to AT0-M"
            move_btn = self._action_button(
                move_label,
                "Switch this game's DLC configuration to the other mode.",
                lambda: self._choose(CHOICE_MOVE),
            )
            self.buttons[CHOICE_MOVE] = move_btn
            grid.addWidget(move_btn, next_row, 0, 1, 2)

        body.addLayout(grid)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setFixedHeight(30)
        cancel_btn.setStyleSheet(
            "QPushButton { background: transparent; color: rgba(255,255,255,0.7);"
            " border: 1px solid rgba(255,255,255,0.14); border-radius: 6px;"
            " padding: 0 16px; font-size: 9pt; }"
            "QPushButton:hover { color: #FFFFFF; border-color: rgba(255,255,255,0.35); }"
        )
        cancel_btn.clicked.connect(self.reject)
        footer.addWidget(cancel_btn)
        body.addLayout(footer)

        self._content_height = body.sizeHint().height()

    def _action_button(
        self,
        text: str,
        tooltip: str,
        on_click,
        *,
        primary: bool = False,
    ) -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFixedHeight(38)
        btn.setToolTip(tooltip)
        if primary:
            btn.setStyleSheet(
                f"""
                QPushButton {{
                    background: rgba({self._r}, {self._g}, {self._b}, 0.16);
                    color: {self.accent_color};
                    border: 1px solid rgba({self._r}, {self._g}, {self._b}, 0.45);
                    border-radius: 8px; font-weight: 700; font-size: 9.5pt;
                }}
                QPushButton:hover {{
                    background: rgba({self._r}, {self._g}, {self._b}, 0.28);
                    border-color: {self.accent_color};
                    color: #FFFFFF;
                }}
                QPushButton:pressed {{
                    background: rgba({self._r}, {self._g}, {self._b}, 0.38);
                }}
                """
            )
        else:
            btn.setStyleSheet(
                f"""
                QPushButton {{
                    background: rgba(255, 255, 255, 0.04);
                    color: rgba(255, 255, 255, 0.88);
                    border: 1px solid rgba(255, 255, 255, 0.12);
                    border-radius: 8px; font-weight: 600; font-size: 9.5pt;
                }}
                QPushButton:hover {{
                    background: rgba(255, 255, 255, 0.08);
                    border-color: rgba({self._r}, {self._g}, {self._b}, 0.55);
                    color: #FFFFFF;
                }}
                QPushButton:pressed {{
                    background: rgba(255, 255, 255, 0.12);
                }}
                """
            )
        btn.clicked.connect(on_click)
        return btn

    # ── Result ──────────────────────────────────────────────────────
    def _choose(self, choice: str) -> None:
        self.choice = choice
        self.accept()

    @classmethod
    def ask(
        cls,
        parent,
        game_data: Dict[str, Any],
        *,
        accent_color: str = "#a1c9fd",
        install_path: str = "",
        is_dlc_only: bool = False,
        managed_by: str = "",
    ) -> Optional[str]:
        """Show the popup and return the chosen CHOICE_* value (None = cancelled)."""
        dlg = cls(
            parent,
            game_data,
            accent_color=accent_color,
            install_path=install_path,
            is_dlc_only=is_dlc_only,
            managed_by=managed_by,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            return dlg.choice
        return None
