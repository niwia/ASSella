"""Checklist popup for read-only verify audit findings.

Per-file checkboxes grouped by problem type (missing / modified /
symlink): checked means repair, unchecked means ignore. Modeled
minimally on FixPreviewDialog's checkbox-row structure.
"""

import logging
from typing import Iterable, Tuple

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.themed_dialog import install_themed_frame
from ui.widgets.elided_label import ElidedLabel
from utils.color_utils import is_light_color, surface_overlay_rgb
from utils.text_format import format_size

logger = logging.getLogger(__name__)

_GROUPS = (
    ("missing", "Missing"),
    ("modified", "Modified or Corrupt"),
    ("symlink", "Symlink Mismatch"),
)


class VerifyFindingsDialog(QDialog):
    """Select which audit findings to repair; result is (choice, checked_paths)."""

    def __init__(
        self,
        parent,
        title: str,
        message: str,
        items: Iterable[Tuple[str, int, str, str]],
    ):
        super().__init__(parent)
        self.setWindowTitle(title or "Verify Found Problems")
        self.resize(640, 500)
        self.setMinimumSize(520, 400)
        self.result = ("cancel", frozenset())
        self._items = list(items)
        self._selected = {path for path, _s, _c, _d in self._items}
        self._checks = []  # list of (QCheckBox, path)
        # Theme-adaptive muted ink, same derivation as DownloadsPreview:
        # rgba(surface_overlay_rgb(window), 0.68 light / 0.66 dark), faint
        # one step lower — readable on light and dark dialogs alike.
        _win = self.palette().color(self.palette().ColorRole.Window).name()
        _ov = surface_overlay_rgb(_win)
        _light = is_light_color(_win)
        self._muted_css = f"rgba({_ov}, {0.68 if _light else 0.66:.2f})"
        self._faint_css = f"rgba({_ov}, {0.62 if _light else 0.60:.2f})"

        body = install_themed_frame(
            self, title=self.windowTitle(), margins=(18, 14, 18, 16), spacing=12
        )

        if message:
            message_lbl = QLabel(message)
            message_lbl.setWordWrap(True)
            body.addWidget(message_lbl)

        header = QHBoxLayout()
        header.addWidget(QLabel("Select files to repair:"))
        header.addStretch(1)
        self.select_all_btn = QPushButton("Select All")
        self.select_all_btn.clicked.connect(self._select_all)
        header.addWidget(self.select_all_btn)
        self.select_none_btn = QPushButton("Select None")
        self.select_none_btn.clicked.connect(self._select_none)
        header.addWidget(self.select_none_btn)
        body.addLayout(header)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(360)
        inner = QWidget()
        rows = QVBoxLayout(inner)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(4)
        for category, label in _GROUPS:
            group = [it for it in self._items if it[2] == category]
            if not group:
                continue
            header_lbl = QLabel(f"{label} ({len(group)})")
            header_lbl.setStyleSheet(
                "font-weight: 700; font-size: 10pt; background: transparent; border: none;"
            )
            rows.addWidget(header_lbl)
            for path, size, _cat, depot_id in group:
                rows.addLayout(self._build_row(path, size, depot_id))
        rows.addStretch(1)
        scroll.setWidget(inner)
        body.addWidget(scroll)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.repair_btn = QPushButton("Repair Selected")
        self.repair_btn.setObjectName("verifyRepairBtn")
        self.repair_btn.clicked.connect(lambda: self._finish("repair"))
        footer.addWidget(self.repair_btn)
        self.full_btn = QPushButton("Full Verify")
        self.full_btn.clicked.connect(lambda: self._finish("full"))
        footer.addWidget(self.full_btn)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(lambda: self._finish("cancel"))
        footer.addWidget(self.cancel_btn)
        body.addLayout(footer)

        self._refresh_repair_btn()

    def _build_row(self, path, size, depot_id) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        cb = QCheckBox()
        cb.setChecked(True)
        cb.setToolTip(path)
        cb.stateChanged.connect(
            lambda state, p=path: self._on_toggle(p, state)
        )
        self._checks.append((cb, path))
        row.addWidget(cb)

        path_lbl = ElidedLabel(path)
        path_lbl.setToolTip(path)
        row.addWidget(path_lbl, 1)

        size_lbl = QLabel(format_size(size) if size else "—")
        size_lbl.setStyleSheet(
            f"color: {self._muted_css}; background: transparent; border: none;"
        )
        row.addWidget(size_lbl)

        if depot_id:
            badge = QLabel(f"depot {depot_id}")
            badge.setStyleSheet(
                f"color: {self._faint_css}; font-size: 8pt;"
                " background: transparent; border: none;"
            )
            row.addWidget(badge)
        return row

    def _on_toggle(self, path, state) -> None:
        if state == Qt.CheckState.Checked.value or state == Qt.CheckState.Checked:
            self._selected.add(path)
        else:
            self._selected.discard(path)
        self._refresh_repair_btn()

    def _refresh_repair_btn(self) -> None:
        count = len(self._selected)
        self.repair_btn.setText(f"Repair Selected ({count})")
        self.repair_btn.setEnabled(count > 0)

    def _select_all(self) -> None:
        for cb, _path in self._checks:
            cb.setChecked(True)

    def _select_none(self) -> None:
        for cb, _path in self._checks:
            cb.setChecked(False)

    def _finish(self, choice: str) -> None:
        self.result = (choice, frozenset(self._selected))
        if choice == "cancel":
            self.reject()
        else:
            self.accept()
