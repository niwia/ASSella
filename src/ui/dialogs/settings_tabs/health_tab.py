import importlib.util
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Tuple

from PyQt6.QtCore import Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import (
    QWidget,
    QFrame,
    QGridLayout,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QCheckBox,
    QScrollArea,
    QSizePolicy,
)
from ui.dialogs.themed_message_box import ThemedMessageBox
from utils.font_safety import status_dot

logger = logging.getLogger(__name__)

STYLE_FIX_CONFIG_BLINK_A = """
    QPushButton {
        background-color: #d97706;
        border: 1px solid #f59e0b;
        border-radius: 8px;
        color: #ffffff;
        padding: 7px 16px;
        font-size: 9.5pt;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: #f59e0b;
        border-color: #fbbf24;
    }
    QPushButton:focus {
        border: 2px solid #ffffff;
    }
    QPushButton:disabled {
        background-color: rgba(217, 119, 6, 0.25) !important;
        border: 1px solid rgba(245, 158, 11, 0.4) !important;
        color: rgba(255, 255, 255, 0.4) !important;
    }
"""

STYLE_FIX_CONFIG_BLINK_B = """
    QPushButton {
        background-color: rgba(217, 119, 6, 0.28);
        border: 1px solid rgba(245, 158, 11, 0.55);
        border-radius: 8px;
        color: #fde68a;
        padding: 7px 16px;
        font-size: 9.5pt;
        font-weight: 600;
    }
    QPushButton:hover {
        background-color: rgba(217, 119, 6, 0.45);
        border-color: rgba(245, 158, 11, 0.85);
    }
    QPushButton:focus {
        border: 2px solid #fde68a;
    }
    QPushButton:disabled {
        background-color: rgba(217, 119, 6, 0.15) !important;
        border: 1px solid rgba(245, 158, 11, 0.3) !important;
        color: rgba(255, 255, 255, 0.4) !important;
    }
"""


def _stop_assfixer_blink(dialog) -> None:
    timer = getattr(dialog, "_assfixer_blink_timer", None)
    if timer is not None and timer.isActive():
        timer.stop()


def _start_assfixer_blink(dialog) -> None:
    repair_btn = getattr(dialog, "assfixer_repair_btn", None)
    if not repair_btn:
        return
    if not hasattr(dialog, "_assfixer_blink_timer"):
        timer = QTimer(dialog)
        dialog._assfixer_blink_timer = timer
        dialog._assfixer_blink_state = False

        def _on_blink_tick():
            btn = getattr(dialog, "assfixer_repair_btn", None)
            if not btn or btn.isHidden():
                if timer.isActive():
                    timer.stop()
                return
            dialog._assfixer_blink_state = not getattr(dialog, "_assfixer_blink_state", False)
            if dialog._assfixer_blink_state:
                btn.setStyleSheet(STYLE_FIX_CONFIG_BLINK_A)
            else:
                btn.setStyleSheet(STYLE_FIX_CONFIG_BLINK_B)

        timer.timeout.connect(_on_blink_tick)

    dialog._assfixer_blink_state = True
    repair_btn.setStyleSheet(STYLE_FIX_CONFIG_BLINK_A)
    if not dialog._assfixer_blink_timer.isActive():
        dialog._assfixer_blink_timer.start(550)


class HealthStatusTile(QPushButton):
    """One flat SLSsteam status row: title/detail on the left, status pill right."""
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self._tile_state = "neutral"
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(52)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setAccessibleName(title)

        tokens = self._surface_tokens()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 10)
        layout.setSpacing(12)

        col = QVBoxLayout()
        col.setSpacing(2)
        col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.title_lbl = QLabel(title)
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setStyleSheet(f"font-size: 9.5pt; font-weight: 600; color: {tokens['ink']}; border: none; background: transparent;")
        self.title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        col.addWidget(self.title_lbl)

        self.detail_lbl = QLabel("")
        self.detail_lbl.setWordWrap(True)
        self.detail_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail_lbl.setStyleSheet(f"font-size: 8.5pt; color: {tokens['ink_muted']}; border: none; background: transparent;")
        self.detail_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        col.addWidget(self.detail_lbl)
        layout.addLayout(col, 1)

        self.status_lbl = QLabel("Checking...")
        self.status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(self.status_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.set_state("neutral", "Checking...")

    def _surface_tokens(self):
        """Ink/tint tokens for the surface this tile sits on (settings bg)."""
        from utils.color_utils import get_raised_surface_tokens
        from utils.settings import get_settings

        settings = get_settings()
        surface = settings.value("background_color", "#111318", type=str) if settings else "#111318"
        return get_raised_surface_tokens(surface)

    def set_state(self, state: str, text: str):
        self._tile_state = state
        self.status_lbl.setText(text)
        if state == "neutral":
            # A stale detail (e.g. an old version tag) must not survive a
            # re-check or a not-installed/unknown answer.
            self.detail_lbl.setText("")

        tokens = self._surface_tokens()
        from utils.color_utils import is_light_color
        from utils.settings import get_settings

        settings = get_settings()
        surface = settings.value("background_color", "#111318", type=str) if settings else "#111318"
        light = is_light_color(surface)

        if state == "ok":
            pill_bg = "rgba(76, 175, 80, 0.16)"
            pill_border = "rgba(76, 175, 80, 0.45)"
            color = "#1e7b34" if light else "#7ee2a8"
        elif state == "warn":
            pill_bg = "rgba(255, 152, 0, 0.16)"
            pill_border = "rgba(255, 152, 0, 0.45)"
            color = "#b45309" if light else "#FFB74D"
        elif state == "error":
            pill_bg = "rgba(244, 67, 54, 0.14)"
            pill_border = "rgba(244, 67, 54, 0.45)"
            color = "#c62828" if light else "#E57373"
        else:
            pill_bg = tokens["tint"]
            pill_border = tokens["border_hover"]
            color = tokens["ink_faint"]

        self.status_lbl.setStyleSheet(
            f"font-size: 8.5pt; font-weight: bold; color: {color}; "
            f"background-color: {pill_bg}; border: 1px solid {pill_border}; "
            "border-radius: 10px; padding: 4px 10px;"
        )
        self.setStyleSheet(f"""
            QPushButton {{
                background-color: transparent;
                border: none;
                border-bottom: 1px solid {tokens["border_hover"]};
                border-radius: 0px;
            }}
            QPushButton:hover {{
                background-color: {tokens["tint_hover"]};
            }}
            QPushButton:pressed {{
                background-color: {tokens["tint_hover"]};
            }}
            QPushButton:focus {{
                background-color: {tokens["tint_hover"]};
                border: 1px solid {color};
                border-bottom: 1px solid {color};
            }}
            QPushButton:disabled {{
                background-color: transparent;
            }}
        """)


class _HealthColumns(QWidget):
    """Left sections + Recommended aside: side by side wide, stacked narrow."""
    _BREAKPOINT = 600

    def __init__(self, left: QWidget, right: QWidget, parent=None):
        super().__init__(parent)
        self._left = left
        self._right = right
        self._wide = None
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(20)
        self._grid.setVerticalSpacing(16)
        self._place(False)

    def _place(self, wide: bool) -> None:
        if wide == self._wide:
            return
        self._wide = wide
        self._grid.removeWidget(self._left)
        self._grid.removeWidget(self._right)
        top = Qt.AlignmentFlag.AlignTop
        if wide:
            self._grid.addWidget(self._left, 0, 0, top)
            self._grid.addWidget(self._right, 0, 1, top)
            self._grid.setColumnStretch(0, 3)
            self._grid.setColumnStretch(1, 2)
        else:
            self._grid.addWidget(self._left, 0, 0, top)
            self._grid.addWidget(self._right, 1, 0, top)
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, 0)

    def resizeEvent(self, event):  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._place(self.width() >= self._BREAKPOINT)


def create_rec_setting_row(title: str, desc: str, checkbox: QCheckBox) -> QWidget:
    """One recommended setting inside the aside: checkbox, then title/description.

    The colours come from the surface the row is drawn on, so the row stays
    legible on a light background too. The checkbox is deliberately left
    unstyled: the application stylesheet already draws it (transparent
    indicator, no border), and a local override only fights that.
    """
    from utils.color_utils import get_raised_surface_tokens
    from utils.settings import get_settings

    settings = get_settings()
    surface = settings.value("background_color", "#111318", type=str) if settings else "#111318"
    tokens = get_raised_surface_tokens(surface)

    row = QWidget()
    row.setObjectName("rec_setting_row")
    row.setStyleSheet("background: transparent; border: none;")
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 6, 0, 6)
    h.setSpacing(10)

    checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
    h.addWidget(checkbox, 0, Qt.AlignmentFlag.AlignVCenter)

    col = QVBoxLayout()
    col.setSpacing(2)

    t_lbl = QLabel(title)
    t_lbl.setWordWrap(True)
    t_lbl.setStyleSheet(f"font-size: 9.5pt; font-weight: 600; color: {tokens['ink']}; border: none; background: transparent;")
    d_lbl = QLabel(desc)
    d_lbl.setStyleSheet(f"font-size: 8.5pt; color: {tokens['ink_muted']}; border: none; background: transparent;")
    d_lbl.setWordWrap(True)

    col.addWidget(t_lbl)
    col.addWidget(d_lbl)
    h.addLayout(col, 1)
    return row


def _sync_health_summary(dialog) -> None:
    """Update the top summary banner from the tiles' last set_state() answers.

    Honest by construction: green only when binary, version and process are
    all "ok". Every independent non-ok tile (plus the PySocks/config
    findings, when present) is listed -- a real problem must not hide
    behind whichever check happened to be evaluated first -- while
    pending ("Checking...") tiles stay neutral instead of being dressed
    up as failures, and a healthy trio still reads "All systems go".
    """
    title_lbl = getattr(dialog, "health_summary_title_lbl", None)
    detail_lbl = getattr(dialog, "health_summary_detail_lbl", None)
    if title_lbl is None or detail_lbl is None:
        return

    def _tile(btn):
        if btn is None:
            return "neutral", "", False
        text = btn.status_lbl.text() if getattr(btn, "status_lbl", None) else ""
        return getattr(btn, "_tile_state", "neutral"), text, True

    bin_state, bin_text, bin_present = _tile(getattr(dialog, "health_sls_bin_btn", None))
    ver_state, ver_text, ver_present = _tile(getattr(dialog, "health_sls_ver_btn", None))
    proc_state, proc_text, proc_present = _tile(getattr(dialog, "health_sls_proc_btn", None))

    # (source, kind, message, single-issue title); kind follows the banner
    # palette: "error"/"warn" are problems, "neutral" is pending/unknown.
    issues: list[tuple[str, str, str, str]] = []

    bin_missing = bin_present and (bin_state == "error" or bin_text == "Not Detected")
    if not bin_present:
        pass  # counted once as "status unknown" below
    elif bin_missing:
        issues.append((
            "binary", "error",
            "SLSsteam not detected. Install SLSsteam with h3adcrab below, then Refresh.",
            "SLSsteam not detected",
        ))
    elif bin_text.startswith("Checking"):
        issues.append((
            "binary", "neutral",
            "Checking for the SLSsteam binary…",
            "Checking SLSsteam…",
        ))
    elif bin_state != "ok":
        issues.append((
            "binary", "neutral",
            "SLSsteam binary status unknown. Refresh to check again.",
            "SLSsteam status unknown",
        ))

    if not ver_present:
        pass  # counted once as "status unknown" below
    elif ver_text.startswith("Checking"):
        issues.append((
            "version", "neutral",
            "Checking the SLSsteam version…",
            "Checking SLSsteam…",
        ))
    elif ver_state == "warn":
        issues.append((
            "version", "warn",
            "SLSsteam update available. Run h3adcrab below to update.",
            "SLSsteam update available",
        ))
    elif ver_state == "error":
        issues.append((
            "version", "error",
            "SLSsteam version could not be confirmed. Refresh to check again.",
            "Version not confirmed",
        ))
    elif ver_state != "ok" and not (bin_missing and ver_text == "Not Installed"):
        # Neutral answers (Unverified / Headcrab / Unknown / a contradictory
        # Not Installed) mean the version could not be confirmed; binary
        # missing already explains a plain Not Installed.
        issues.append((
            "version", "warn",
            "SLSsteam version could not be confirmed. Refresh to check again.",
            "Version not confirmed",
        ))

    if not proc_present:
        pass  # counted once as "status unknown" below
    elif proc_text.startswith("Checking"):
        issues.append((
            "process", "neutral",
            "Checking the SLSsteam process…",
            "Checking SLSsteam…",
        ))
    elif proc_state == "warn" or (proc_state != "ok" and not bin_missing):
        # A neutral Inactive next to a missing binary is the same finding
        # restated; a warn (or any non-ok with a binary) stands on its own.
        proc_msg = (
            "SLSsteam process not running. Start Steam after installing SLSsteam, then Refresh."
            if bin_missing
            else "SLSsteam is not running. Start Steam, then Refresh."
        )
        issues.append(("process", "warn", proc_msg, "SLSsteam is not running"))

    if not (bin_present and ver_present and proc_present):
        issues.append((
            "status", "neutral",
            "SLSsteam status unknown. Refresh to check the SLSsteam status again.",
            "SLSsteam status unknown",
        ))

    # Independent findings that live outside the three tiles.
    pysocks_lbl = getattr(dialog, "health_pysocks_warning_lbl", None)
    if pysocks_lbl is not None and pysocks_lbl.text():
        issues.append((
            "pysocks", "warn", pysocks_lbl.text(), "PySocks missing",
        ))
    cfg_lbl = getattr(dialog, "assfixer_status_lbl", None)
    if cfg_lbl is not None and cfg_lbl.text().startswith("[!]"):
        cfg_detail = cfg_lbl.text()[3:].strip()
        issues.append((
            "config", "warn",
            f"SLS config needs repair/resync: {cfg_detail}" if cfg_detail
            else "SLS config needs repair/resync.",
            "SLS config needs repair",
        ))

    problems = [issue for issue in issues if issue[1] in ("error", "warn")]
    pending = [issue for issue in issues if issue[1] == "neutral"]

    if not issues:
        kind = "ok"
        title = "All systems go"
        if ver_text == "Up to date!":
            detail = "SLSsteam is detected, up to date and running."
        else:
            detail = "SLSsteam is detected and running."
    else:
        detail = "\n".join(f"• {message}" for _src, _k, message, _t in issues)
        if any(k == "error" for _s, k, _m, _t in problems):
            kind = "error"
        elif problems:
            kind = "warn"
        else:
            kind = "neutral"
        if len(problems) == 1 and not pending:
            title = problems[0][3]
        elif problems:
            title = f"{len(problems)} health issue(s) need attention"
            if pending:
                title += " — still checking"
        elif any("Checking" in message for _s, _k, message, _t in pending):
            title = "Checking SLSsteam…"
        else:
            title = "SLSsteam status unknown"

    title_lbl.setText(title)
    detail_lbl.setText(detail)

    from utils.color_utils import get_raised_surface_tokens, is_light_color

    settings = getattr(dialog, "settings", None)
    surface = str(settings.value("background_color", "#111318")) if settings else "#111318"
    tokens = get_raised_surface_tokens(surface)
    light = is_light_color(surface)
    palette = {
        "ok": ("rgba(76, 175, 80, 0.14)", "rgba(76, 175, 80, 0.40)", "#1e7b34" if light else "#7ee2a8"),
        "warn": ("rgba(255, 152, 0, 0.14)", "rgba(255, 152, 0, 0.45)", "#b45309" if light else "#FFB74D"),
        "error": ("rgba(244, 67, 54, 0.12)", "rgba(244, 67, 54, 0.45)", "#c62828" if light else "#E57373"),
        "neutral": (tokens["tint_hover"], tokens["border_hover"], tokens["ink"]),
    }
    bg, border, ink = palette[kind]
    title_lbl.setStyleSheet(f"font-size: 15pt; font-weight: 800; color: {ink}; border: none; background: transparent;")
    detail_lbl.setStyleSheet(f"font-size: 9pt; color: {tokens['ink_muted']}; border: none; background: transparent;")
    frame = getattr(dialog, "health_summary_frame", None)
    if frame is not None:
        frame.setStyleSheet(
            f"QFrame#health_summary_frame {{ background-color: {bg}; "
            f"border: 1px solid {border}; border-radius: 16px; }}"
        )


def create_health_tab(dialog) -> QWidget:
    """Create the consolidated Health settings tab combining SLS status, SLS config, and Recommended Settings."""
    tab = QWidget()
    tab.setStyleSheet("background: transparent;")
    dialog.health_tab = tab

    outer_layout = QVBoxLayout(tab)
    outer_layout.setContentsMargins(0, 0, 0, 0)

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setStyleSheet("QScrollArea { border: none; background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
    if scroll.viewport():
        scroll.viewport().setStyleSheet("background: transparent;")

    container = QWidget()
    container.setStyleSheet("background: transparent;")
    layout = QVBoxLayout(container)
    layout.setContentsMargins(18, 16, 18, 18)
    layout.setSpacing(4)

    # Surface polarity for the labels/buttons below (dialog stylesheet
    # already covers plain buttons; labels need the ink explicitly).
    from utils.color_utils import get_best_foreground_color, is_light_color, surface_overlay_rgb

    _bg = str(dialog.settings.value("background_color", "#111318"))
    _ov = surface_overlay_rgb(_bg)
    _ink = get_best_foreground_color(_bg, dark_color="#121214", light_color="#FFFFFF")
    _light = is_light_color(_bg)
    _danger_ink = "#c62828" if _light else "#fca5a5"

    def _pill_style(danger: bool = False) -> str:
        if danger:
            return f"""
                QPushButton {{
                    background-color: transparent;
                    border: 1px solid rgba(239, 68, 68, 0.45);
                    border-radius: 16px;
                    color: {_danger_ink};
                    padding: 6px 16px;
                    font-size: 9pt;
                    font-weight: 600;
                }}
                QPushButton:hover {{
                    background-color: rgba(239, 68, 68, 0.18);
                    border-color: rgba(239, 68, 68, 0.65);
                    color: {_ink};
                }}
                QPushButton:focus {{
                    border: 2px solid rgba(239, 68, 68, 0.8);
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.05);
                    color: rgba({_ov}, 0.35);
                    border: 1px solid rgba({_ov}, 0.1);
                }}
            """
        return f"""
            QPushButton {{
                background-color: transparent;
                border: 1px solid rgba({_ov}, 0.30);
                border-radius: 16px;
                color: {_ink};
                padding: 6px 16px;
                font-size: 9pt;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.12);
                border-color: {dialog.accent_color};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.20);
                border-color: {dialog.accent_color};
            }}
            QPushButton:focus {{
                border: 2px solid {dialog.accent_color};
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.05) !important;
                border: 1px solid rgba({_ov}, 0.1) !important;
                color: rgba({_ov}, 0.35) !important;
            }}
        """

    def _pill_button(text: str, danger: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumHeight(32)
        btn.setStyleSheet(_pill_style(danger))
        return btn

    def _section_title(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            f"font-size: 11.5pt; font-weight: bold; color: {_ink}; "
            "border: none; background: transparent; margin-top: 16px; margin-bottom: 2px;"
        )
        return lbl

    def _flat_row(title: str, desc: str = ""):
        """Flat web-style row: title/description left, controls right, hairline below."""
        row = QWidget()
        row.setObjectName("health_flat_row")
        row.setStyleSheet(
            f"QWidget#health_flat_row {{ background: transparent; "
            f"border-bottom: 1px solid rgba({_ov}, 0.12); }}"
        )
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 10, 0, 10)
        h.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        t_lbl = QLabel(title)
        t_lbl.setWordWrap(True)
        t_lbl.setStyleSheet(f"font-size: 9.5pt; font-weight: 600; color: {_ink}; border: none; background: transparent;")
        d_lbl = QLabel(desc)
        d_lbl.setWordWrap(True)
        d_lbl.setStyleSheet(f"font-size: 8.5pt; color: rgba({_ov}, 0.6); border: none; background: transparent;")
        col.addWidget(t_lbl)
        col.addWidget(d_lbl)
        h.addLayout(col, 1)
        right = QHBoxLayout()
        right.setSpacing(8)
        h.addLayout(right, 0)
        return row, right, d_lbl

    # PySocks backs Stealth-routed updates; warn up front when the interpreter
    # running ASSella lacks it (e.g. launched with /usr/bin/python3).
    if importlib.util.find_spec("socks") is None:
        pysocks_warning = QLabel(
            "PySocks missing — Stealth-routed updates will fail. "
            "Install PySocks in the Python environment running ASSella."
        )
        pysocks_warning.setWordWrap(True)
        pysocks_warning.setAccessibleName("PySocks missing warning")
        pysocks_warning.setAccessibleDescription(pysocks_warning.text())
        pysocks_warning.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        pysocks_warning.setStyleSheet(
            f"color: {_ink}; background-color: rgba({_ov}, 0.08); "
            f"border: 1px solid rgba({_ov}, 0.35); border-radius: 12px; "
            "padding: 8px 12px; font-size: 9pt; font-weight: 600;"
        )
        dialog.health_pysocks_warning_lbl = pysocks_warning
        layout.addWidget(pysocks_warning)

    # ── Summary banner (synced from the tiles by _sync_health_summary) ────
    summary_frame = QFrame()
    summary_frame.setObjectName("health_summary_frame")
    dialog.health_summary_frame = summary_frame
    summary_layout = QHBoxLayout(summary_frame)
    summary_layout.setContentsMargins(18, 14, 18, 14)
    summary_layout.setSpacing(12)
    summary_col = QVBoxLayout()
    summary_col.setSpacing(2)
    dialog.health_summary_title_lbl = QLabel("Checking SLSsteam…")
    dialog.health_summary_title_lbl.setWordWrap(True)
    dialog.health_summary_title_lbl.setStyleSheet(f"font-size: 15pt; font-weight: 800; color: {_ink}; border: none; background: transparent;")
    summary_col.addWidget(dialog.health_summary_title_lbl)
    dialog.health_summary_detail_lbl = QLabel("Checking binary, version and process…")
    dialog.health_summary_detail_lbl.setWordWrap(True)
    dialog.health_summary_detail_lbl.setStyleSheet(f"font-size: 9pt; color: rgba({_ov}, 0.6); border: none; background: transparent;")
    summary_col.addWidget(dialog.health_summary_detail_lbl)
    summary_layout.addLayout(summary_col, 1)

    dialog.health_refresh_btn = _pill_button("Refresh")
    dialog.health_refresh_btn.setToolTip("Re-check SLSsteam binary, version and process.")
    dialog.health_refresh_btn.clicked.connect(lambda: refresh_health_tab_status(dialog))
    summary_layout.addWidget(dialog.health_refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
    layout.addWidget(summary_frame)

    # ── Main column (SLSsteam / Config / Maintenance) + Recommended aside ─
    left_widget = QWidget()
    left_widget.setStyleSheet("background: transparent;")
    left_widget.setMinimumWidth(0)
    left_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    left_layout = QVBoxLayout(left_widget)
    left_layout.setContentsMargins(0, 0, 0, 0)
    left_layout.setSpacing(2)

    # ── 1. SLSsteam status rows ───────────────────────────────────────────
    left_layout.addWidget(_section_title("SLSsteam"))

    dialog.health_sls_bin_btn = HealthStatusTile("Binary")
    dialog.health_sls_bin_btn.clicked.connect(lambda: on_sls_bin_tile_clicked(dialog))
    left_layout.addWidget(dialog.health_sls_bin_btn)
    # The binary row's description is the detected path (set on refresh).
    dialog.health_sls_path_lbl = dialog.health_sls_bin_btn.detail_lbl
    dialog.health_sls_path_lbl.setText("Checking...")
    dialog.health_sls_path_lbl.setStyleSheet(f"color: rgba({_ov}, 0.5); font-size: 8.5pt; font-family: monospace; border: none; background: transparent;")

    dialog.health_sls_ver_btn = HealthStatusTile("Version")
    dialog.health_sls_ver_btn.clicked.connect(lambda: on_sls_version_tile_clicked(dialog))
    left_layout.addWidget(dialog.health_sls_ver_btn)

    dialog.health_sls_proc_btn = HealthStatusTile("Process")
    dialog.health_sls_proc_btn.clicked.connect(lambda: refresh_health_tab_status(dialog))
    left_layout.addWidget(dialog.health_sls_proc_btn)

    # ── 2. SLS Config (Linux/Steam Deck) ──────────────────────────────────
    if sys.platform == "linux":
        left_layout.addWidget(_section_title("Config"))

        cfg_row, cfg_btns, _cfg_desc = _flat_row(
            "config.yaml",
            "Compare ~/.config/SLSsteam/config.yaml with the upstream template.",
        )

        dialog.assfixer_restore_btn = _pill_button("Restore Backup")
        try:
            from utils.assfixer import has_config_backup
            dialog.assfixer_restore_btn.setEnabled(has_config_backup())
        except Exception:
            dialog.assfixer_restore_btn.setEnabled(False)
        dialog.assfixer_restore_btn.clicked.connect(lambda: run_assfixer_restore(dialog))
        cfg_btns.addWidget(dialog.assfixer_restore_btn)

        dialog.assfixer_check_btn = _pill_button("Check")
        dialog.assfixer_check_btn.clicked.connect(lambda: run_assfixer_check(dialog))
        cfg_btns.addWidget(dialog.assfixer_check_btn)

        dialog.assfixer_repair_btn = QPushButton("Fix Config")
        dialog.assfixer_repair_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        dialog.assfixer_repair_btn.setStyleSheet(STYLE_FIX_CONFIG_BLINK_A)
        dialog.assfixer_repair_btn.setEnabled(False)
        dialog.assfixer_repair_btn.clicked.connect(lambda: run_assfixer_repair(dialog))
        cfg_btns.addWidget(dialog.assfixer_repair_btn)

        left_layout.addWidget(cfg_row)

        dialog.assfixer_status_lbl = QLabel("")
        dialog.assfixer_status_lbl.setStyleSheet(f"color: rgba({_ov}, 0.65); font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
        dialog.assfixer_status_lbl.setWordWrap(True)
        dialog.assfixer_status_lbl.hide()
        left_layout.addWidget(dialog.assfixer_status_lbl)

        # Only show Fix Config and start blinking if scan / boot check detected issues
        try:
            from utils import assfixer
            boot_st = getattr(assfixer, "boot_status", None)
            if boot_st == "needs_fix":
                dialog.assfixer_repair_btn.setEnabled(True)
                dialog.assfixer_repair_btn.show()
                _start_assfixer_blink(dialog)
                issues = getattr(assfixer, "boot_issues", [])
                if issues:
                    dialog.assfixer_status_lbl.setText(f"[!] SLS config has {len(issues)} issue(s) needing fix")
                    dialog.assfixer_status_lbl.setToolTip("\n".join(issues))
                    dialog.assfixer_status_lbl.setStyleSheet("color: #e0af68; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
                    dialog.assfixer_status_lbl.show()
            else:
                dialog.assfixer_repair_btn.hide()
        except Exception as e:
            logger.debug(f"Failed to check boot_status for health tab: {e}")
            dialog.assfixer_repair_btn.hide()

    # ── 3. Maintenance tools ──────────────────────────────────────────────
    left_layout.addWidget(_section_title("Maintenance tools"))

    from utils.helpers import is_arm64, is_nixos
    _crab_unsupported_reason = ""
    if is_nixos():
        _crab_unsupported_reason = "Headcrab is not supported on NixOS"
    elif is_arm64():
        _crab_unsupported_reason = "Headcrab is not supported on ARM64"

    h3_row, h3_btns, _h3_desc = _flat_row(
        "h3adcrab",
        _crab_unsupported_reason or "Install or update SLSsteam via the Headcrab installer.",
    )
    dialog.health_h3adcrab_btn = _pill_button("Run")
    if _crab_unsupported_reason:
        dialog.health_h3adcrab_btn.setEnabled(False)
        dialog.health_h3adcrab_btn.setCursor(Qt.CursorShape.ForbiddenCursor)
        dialog.health_h3adcrab_btn.setToolTip(_crab_unsupported_reason)
    else:
        dialog.health_h3adcrab_btn.setToolTip("Install or update SLSsteam via Headcrab installer")
        dialog.health_h3adcrab_btn.clicked.connect(lambda: on_h3adcrab_clicked(dialog))
    h3_btns.addWidget(dialog.health_h3adcrab_btn)
    left_layout.addWidget(h3_row)

    small_row, small_btns, _small_desc = _flat_row("smallcrab", "Unavailable")
    dialog.health_smallcrab_btn = _pill_button("Run")
    dialog.health_smallcrab_btn.setEnabled(False)
    dialog.health_smallcrab_btn.setCursor(Qt.CursorShape.ForbiddenCursor)
    dialog.health_smallcrab_btn.setToolTip("smallcrab installer is temporarily disabled")
    small_btns.addWidget(dialog.health_smallcrab_btn)
    left_layout.addWidget(small_row)

    r3_row, r3_btns, _r3_desc = _flat_row(
        "r3set-crab",
        _crab_unsupported_reason or "Uninstall SLSsteam/Headcrab and reset Steam to vanilla.",
    )
    dialog.health_r3set_crab_btn = _pill_button("Reset…")
    if _crab_unsupported_reason:
        dialog.health_r3set_crab_btn.setEnabled(False)
        dialog.health_r3set_crab_btn.setCursor(Qt.CursorShape.ForbiddenCursor)
        dialog.health_r3set_crab_btn.setToolTip(_crab_unsupported_reason)
    else:
        dialog.health_r3set_crab_btn.setStyleSheet(_pill_style(danger=True))
        dialog.health_r3set_crab_btn.setToolTip("Uninstall SLSsteam/Headcrab and reset Steam to vanilla")
        dialog.health_r3set_crab_btn.clicked.connect(lambda: on_r3set_crab_clicked(dialog))
    r3_btns.addWidget(dialog.health_r3set_crab_btn)
    left_layout.addWidget(r3_row)

    steam_row, steam_btns, steam_desc = _flat_row("Steam updates", "")
    dialog.health_steam_updates_lbl = steam_desc
    dialog.health_steam_updates_btn = _pill_button("Disable Steam Updates")
    dialog.health_steam_updates_btn.setToolTip("Steam reads steam.cfg when it starts, so this applies on the next Steam start.")
    dialog.health_steam_updates_btn.clicked.connect(lambda: on_steam_updates_clicked(dialog))
    steam_btns.addWidget(dialog.health_steam_updates_btn)
    left_layout.addWidget(steam_row)
    refresh_steam_updates_control(dialog)

    # ── 4. Recommended settings (rounded aside) ───────────────────────────
    rec_aside = QFrame()
    rec_aside.setObjectName("health_rec_aside")
    rec_aside.setStyleSheet(
        f"QFrame#health_rec_aside {{ background-color: rgba({_ov}, 0.06); "
        f"border: 1px solid rgba({_ov}, 0.12); border-radius: 16px; }}"
    )
    rec_aside.setMinimumWidth(0)
    rec_aside.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    rec_layout = QVBoxLayout(rec_aside)
    rec_layout.setContentsMargins(16, 14, 16, 14)
    rec_layout.setSpacing(6)

    rec_header_row = QHBoxLayout()
    rec_header_row.setSpacing(8)
    rec_title_lbl = QLabel("Recommended settings")
    rec_title_lbl.setWordWrap(True)
    rec_title_lbl.setStyleSheet(f"font-size: 11pt; font-weight: bold; color: {_ink}; border: none; background: transparent;")
    rec_header_row.addWidget(rec_title_lbl, 1)

    dialog.rec_score_badge = QLabel(f"{status_dot()} Checking...")
    dialog.rec_score_badge.setStyleSheet(
        f"font-size: 8.5pt; font-weight: bold; color: rgba({_ov}, 0.65); "
        f"background: rgba({_ov}, 0.08); border: 1px solid rgba({_ov}, 0.15); "
        "border-radius: 10px; padding: 3px 8px;"
    )
    rec_header_row.addWidget(dialog.rec_score_badge, 0, Qt.AlignmentFlag.AlignTop)
    rec_layout.addLayout(rec_header_row)

    rec_desc = QLabel("For the best ASSella workflow.")
    rec_desc.setStyleSheet(f"color: rgba({_ov}, 0.6); font-size: 8.5pt; font-weight: 400; border: none; background: transparent;")
    rec_desc.setWordWrap(True)
    rec_layout.addWidget(rec_desc)

    # Checkboxes
    dialog.twp_chk_smart = None
    dialog.twp_chk_gateway = None

    dialog.twp_chk_sls_api = QCheckBox()
    dialog.twp_chk_sls_api.setChecked(dialog.settings.value("experimental_acf_independent", False, type=bool))
    dialog.twp_chk_sls_api.toggled.connect(lambda: on_rec_setting_toggled(dialog))
    rec_layout.addWidget(create_rec_setting_row(
        "SLSsteam Native API",
        "Registers games with Steam automatically.",
        dialog.twp_chk_sls_api,
    ))

    dialog.twp_chk_achievements = QCheckBox()
    dialog.twp_chk_achievements.setChecked(not dialog.settings.value("generate_achievements", True, type=bool))
    dialog.twp_chk_achievements.toggled.connect(lambda: on_rec_setting_toggled(dialog))
    rec_layout.addWidget(create_rec_setting_row(
        "Skip achievement generation",
        "Faster downloads.",
        dialog.twp_chk_achievements,
    ))

    dialog.twp_chk_macos = QCheckBox()
    dialog.twp_chk_macos.setChecked(dialog.settings.value("hide_macos_depots", False, type=bool))
    dialog.twp_chk_macos.toggled.connect(lambda: on_rec_setting_toggled(dialog))
    rec_layout.addWidget(create_rec_setting_row(
        "Hide platform clutter",
        "Hides macOS and Android depots.",
        dialog.twp_chk_macos,
    ))

    dialog.health_apply_rec_btn = QPushButton("Apply settings")
    dialog.health_apply_rec_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    dialog.health_apply_rec_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    dialog.health_apply_rec_btn.setMinimumHeight(34)
    _on_accent = get_best_foreground_color(
        str(dialog.accent_color), dark_color="#121214", light_color="#FFFFFF"
    )
    dialog.health_apply_rec_btn.setStyleSheet(f"""
        QPushButton {{
            background-color: {dialog.accent_color};
            color: {_on_accent};
            border: 1px solid {dialog.accent_color};
            border-radius: 16px;
            padding: 6px 16px;
            font-size: 9.5pt;
            font-weight: bold;
        }}
        QPushButton:hover {{
            background-color: rgba({_ov}, 0.18);
            color: {_ink};
            border-color: {dialog.accent_color};
        }}
        QPushButton:pressed {{
            background-color: rgba({_ov}, 0.24);
            color: {_ink};
            border-color: {dialog.accent_color};
        }}
        QPushButton:focus {{
            border: 2px solid {dialog.accent_color};
        }}
        QPushButton:disabled {{
            background-color: rgba({_ov}, 0.05) !important;
            border: 1px solid rgba({_ov}, 0.1) !important;
            color: rgba({_ov}, 0.28) !important;
        }}
    """)
    dialog.health_apply_rec_btn.clicked.connect(lambda: apply_health_recommended_settings(dialog))
    rec_layout.addSpacing(6)
    rec_layout.addWidget(dialog.health_apply_rec_btn)

    layout.addWidget(_HealthColumns(left_widget, rec_aside))
    layout.addStretch()
    scroll.setWidget(container)
    outer_layout.addWidget(scroll)

    _sync_health_summary(dialog)
    dialog.tab_widget.addTab(tab, "Health")
    QTimer.singleShot(50, lambda: refresh_health_tab_status(dialog, automatic=True))
    return tab


def refresh_health_tab_status(dialog, automatic: bool = False) -> None:
    """Refresh binary, process, and version freshness in the Health tab."""
    if not hasattr(dialog, "health_sls_bin_btn") or not dialog.health_sls_bin_btn:
        return

    from ui.dialogs.settings_sls import get_sls_paths
    from utils.slssteam_integration import is_slssteam_process_active, is_steam_process_running

    paths = get_sls_paths()
    installed = paths.get("detected", False)
    so_path = paths.get("so_path", "")
    steam_running = is_steam_process_running()
    sls_active = is_slssteam_process_active()

    # 1. SLSsteam Binary
    if installed:
        dialog.health_sls_bin_btn.set_state("ok", "Detected")
        if hasattr(dialog, "health_sls_path_lbl") and dialog.health_sls_path_lbl:
            dialog.health_sls_path_lbl.setText(so_path)
    else:
        dialog.health_sls_bin_btn.set_state("error", "Not Detected")
        if hasattr(dialog, "health_sls_path_lbl") and dialog.health_sls_path_lbl:
            dialog.health_sls_path_lbl.setText("Not detected")

    # 2. SLS Process
    if not steam_running:
        dialog.health_sls_proc_btn.set_state("neutral", "Inactive")
    elif sls_active:
        dialog.health_sls_proc_btn.set_state("ok", "Active")
    else:
        dialog.health_sls_proc_btn.set_state("warn" if installed else "neutral", "Inactive")

    # 3. Version Check
    if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
        dialog.health_sls_ver_btn.title_lbl.setText("Version")
    if automatic:
        # Automatic opens (build/revisit) must not duplicate the boot
        # network check: apply the cached answer synchronously. A still
        # empty cache keeps the tile on "Checking..." until the boot
        # check lands and the page is next opened/refreshed.
        from utils.slssteam_integration import check_slssteam_binary_is_latest

        res = check_slssteam_binary_is_latest(cached_only=True)
        if not installed:
            dialog.health_sls_ver_btn.set_state("neutral", "Not Installed")
        elif res.get("status") != "checking":
            handle_sls_version_check_done(dialog, res)
    else:
        dialog.health_sls_ver_btn.set_state("neutral", "Checking...")

        def _ver_worker():
            try:
                from utils.slssteam_integration import check_slssteam_binary_is_latest
                res = check_slssteam_binary_is_latest()
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            dialog.sls_version_check_signal.emit(res)

        threading.Thread(target=_ver_worker, daemon=True).start()

    update_rec_score_badge(dialog)

    refresh_steam_updates_control(dialog)
    _sync_health_summary(dialog)


def handle_sls_version_check_done(dialog, result: dict) -> None:
    if not hasattr(dialog, "health_sls_ver_btn") or not dialog.health_sls_ver_btn:
        return

    status = result.get("status", "error")
    tag = result.get("release_tag") or ""
    if status == "up_to_date":
        if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
            dialog.health_sls_ver_btn.title_lbl.setText("Version")
        if hasattr(dialog.health_sls_ver_btn, "detail_lbl"):
            dialog.health_sls_ver_btn.detail_lbl.setText(tag)
        dialog.health_sls_ver_btn.set_state("ok", "Up to date!")
    elif status == "outdated":
        if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
            dialog.health_sls_ver_btn.title_lbl.setText("Version")
        if hasattr(dialog.health_sls_ver_btn, "detail_lbl"):
            dialog.health_sls_ver_btn.detail_lbl.setText(tag)
        dialog.health_sls_ver_btn.set_state("warn", "Update!")
    elif status == "no_local":
        if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
            dialog.health_sls_ver_btn.title_lbl.setText("Version")
        dialog.health_sls_ver_btn.set_state("neutral", "Not Installed")
    else:
        from ui.dialogs.settings_sls import is_headcrab_installed, get_sls_paths
        paths = get_sls_paths()
        if paths.get("detected"):
            if is_headcrab_installed():
                if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
                    dialog.health_sls_ver_btn.title_lbl.setText("Version")
                dialog.health_sls_ver_btn.set_state("neutral", "Headcrab")
            else:
                if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
                    dialog.health_sls_ver_btn.title_lbl.setText("Version")
                dialog.health_sls_ver_btn.set_state("neutral", "Unverified")
        else:
            if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
                dialog.health_sls_ver_btn.title_lbl.setText("Version")
            dialog.health_sls_ver_btn.set_state("neutral", "Unknown")

    # The worker refreshed the shared version cache; let the Home strip
    # apply the same answer instead of waiting for its next refresh.
    _refresh_main_window_status(dialog)
    _sync_health_summary(dialog)


def on_sls_bin_tile_clicked(dialog) -> None:
    from ui.dialogs.settings_sls import get_sls_paths
    from utils.helpers import is_arm64, is_nixos
    installed = get_sls_paths().get("detected", False)
    if not installed:
        if is_nixos() or is_arm64():
            return
        on_h3adcrab_clicked(dialog)
        return
    refresh_health_tab_status(dialog)


def on_sls_version_tile_clicked(dialog) -> None:
    from utils.helpers import is_arm64, is_nixos
    current_status = getattr(dialog.health_sls_ver_btn, "status_lbl", None)
    status_text = current_status.text() if current_status else ""
    if "Update!" in status_text:
        if is_nixos() or is_arm64():
            return
        reply = ThemedMessageBox.question(
            dialog,
            "SLSsteam Update Available",
            "A newer SLSsteam build is available. Run Headcrab to install or update?",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.Yes
        )
        if reply == ThemedMessageBox.StandardButton.Yes:
            on_h3adcrab_clicked(dialog)
            return

    if hasattr(dialog.health_sls_ver_btn, "title_lbl"):
        dialog.health_sls_ver_btn.title_lbl.setText("Version")
    dialog.health_sls_ver_btn.set_state("neutral", "Checking...")
    _sync_health_summary(dialog)

    def _ver_worker():
        try:
            from utils.slssteam_integration import check_slssteam_binary_is_latest
            res = check_slssteam_binary_is_latest(force_refresh=True)
        except Exception as e:
            res = {"status": "error", "error": str(e)}
        dialog.sls_version_check_signal.emit(res)

    threading.Thread(target=_ver_worker, daemon=True).start()


def on_rec_setting_toggled(dialog) -> None:
    update_rec_score_badge(dialog)


def update_rec_score_badge(dialog) -> None:
    if not hasattr(dialog, "rec_score_badge") or not dialog.rec_score_badge:
        return
    chk_list = [
        getattr(dialog, "twp_chk_gateway", None),
        getattr(dialog, "twp_chk_sls_api", None),
        getattr(dialog, "twp_chk_achievements", None),
        getattr(dialog, "twp_chk_macos", None),
    ]
    active_count = sum(1 for chk in chk_list if chk and chk.isChecked())
    total = sum(chk is not None for chk in chk_list)
    from utils.color_utils import is_light_color

    _settings = getattr(dialog, "settings", None)
    _surface = str(_settings.value("background_color", "#111318")) if _settings else "#111318"
    _light = is_light_color(_surface)
    if active_count == total:
        dialog.rec_score_badge.setText(f"{status_dot()} {active_count}/{total} Optimal")
        dialog.rec_score_badge.setStyleSheet(
            f"font-size: 8.5pt; font-weight: bold; color: {'#1e7b34' if _light else '#81C784'}; "
            "background: rgba(76, 175, 80, 0.12); "
            "border: 1px solid rgba(76, 175, 80, 0.35); "
            "border-radius: 10px; padding: 3px 8px;"
        )
        if hasattr(dialog, "health_apply_rec_btn") and dialog.health_apply_rec_btn:
            dialog.health_apply_rec_btn.setEnabled(False)
            dialog.health_apply_rec_btn.setToolTip("All recommended settings are already applied.")
    else:
        dialog.rec_score_badge.setText(f"{status_dot()} {active_count}/{total} Recommended")
        dialog.rec_score_badge.setStyleSheet(
            f"font-size: 8.5pt; font-weight: bold; color: {'#b45309' if _light else '#FFB74D'}; "
            "background: rgba(255, 152, 0, 0.12); "
            "border: 1px solid rgba(255, 152, 0, 0.35); "
            "border-radius: 10px; padding: 3px 8px;"
        )
        if hasattr(dialog, "health_apply_rec_btn") and dialog.health_apply_rec_btn:
            dialog.health_apply_rec_btn.setEnabled(True)
            dialog.health_apply_rec_btn.setToolTip("Click to apply all recommended settings.")


def apply_health_recommended_settings(dialog) -> None:
    if hasattr(dialog, "twp_chk_gateway") and dialog.twp_chk_gateway:
        dialog.twp_chk_gateway.setChecked(True)
    if hasattr(dialog, "twp_chk_sls_api") and dialog.twp_chk_sls_api:
        dialog.twp_chk_sls_api.setChecked(True)
    if hasattr(dialog, "twp_chk_achievements") and dialog.twp_chk_achievements:
        dialog.twp_chk_achievements.setChecked(True)
    if hasattr(dialog, "twp_chk_macos") and dialog.twp_chk_macos:
        dialog.twp_chk_macos.setChecked(True)

    dialog.settings.setValue("smart_depot_selection", True)

    try:
        from ui.dialogs.settings_sls import get_sls_paths
        sls_detected = get_sls_paths().get("detected", False)
    except Exception:
        sls_detected = False

    if sls_detected:
        dialog.settings.setValue("experimental_acf_independent", True)
        dialog.settings.setValue("sls_config_management", True)

    dialog.settings.setValue("generate_achievements", False)
    dialog.settings.setValue("hide_macos_depots", True)
    dialog.settings.setValue("hide_android_depots", True)
    dialog.settings.sync()

    if hasattr(dialog, "isp_gateway_combo") and dialog.isp_gateway_combo:
        idx = dialog.isp_gateway_combo.findData("auto")
        if idx >= 0:
            dialog.isp_gateway_combo.setCurrentIndex(idx)
    if hasattr(dialog, "experimental_acf_independent_checkbox") and dialog.experimental_acf_independent_checkbox:
        dialog.experimental_acf_independent_checkbox.setChecked(sls_detected)
    if hasattr(dialog, "achievements_checkbox") and dialog.achievements_checkbox:
        dialog.achievements_checkbox.setChecked(False)
    if hasattr(dialog, "hide_macos_depots_checkbox") and dialog.hide_macos_depots_checkbox:
        dialog.hide_macos_depots_checkbox.setChecked(True)
    if hasattr(dialog, "hide_android_depots_checkbox") and dialog.hide_android_depots_checkbox:
        dialog.hide_android_depots_checkbox.setChecked(True)

    update_rec_score_badge(dialog)
    ThemedMessageBox.information(dialog, "Settings Applied", "Recommended workflow settings applied successfully!")


def run_assfixer_check(dialog) -> None:
    logger.info("ASSfixer check triggered from Settings.")
    dialog.assfixer_check_btn.setEnabled(False)
    dialog.assfixer_status_lbl.setText("Checking config against upstream template...")
    dialog.assfixer_status_lbl.setStyleSheet("color: #7aa2f7; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
    dialog.assfixer_status_lbl.show()

    def _target():
        try:
            from utils.assfixer import check_config_status
            res = check_config_status(online=True)
        except Exception as e:
            res = (True, f"Check failed: {e}", [str(e)])
        dialog.assfixer_done_signal.emit(res)

    t = threading.Thread(target=_target, daemon=True)
    t.start()


def handle_assfixer_check_done(dialog, result) -> None:
    needs_repair, summary, details = result
    logger.info(f"ASSfixer check UI handler received result: needs_repair={needs_repair}, summary='{summary}', details_count={len(details)}")
    dialog.assfixer_check_btn.setEnabled(True)
    if needs_repair:
        dialog.assfixer_repair_btn.setEnabled(True)
        dialog.assfixer_repair_btn.show()
        _start_assfixer_blink(dialog)
        dialog.assfixer_status_lbl.setText(f"[!] {summary}")
        dialog.assfixer_status_lbl.setStyleSheet("color: #e0af68; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
        if details:
            dialog.assfixer_status_lbl.setToolTip("\n".join(details))
        dialog.assfixer_status_lbl.show()
        try:
            from utils import assfixer
            assfixer.boot_status = "needs_fix"
            assfixer.boot_issues = details[:] if details else [summary]
        except Exception as _silent_err:
            logger.debug("[health_tab] handle_assfixer_check_done: ignored %s", _silent_err, exc_info=False)
    else:
        _stop_assfixer_blink(dialog)
        dialog.assfixer_repair_btn.hide()
        dialog.assfixer_status_lbl.setText(f"[OK] {summary}")
        dialog.assfixer_status_lbl.setStyleSheet("color: #9ece6a; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
        dialog.assfixer_status_lbl.setToolTip("")
        dialog.assfixer_status_lbl.show()
        try:
            from utils import assfixer
            assfixer.boot_status = "optimal"
            assfixer.boot_issues = []
        except Exception as _silent_err:
            logger.debug("[health_tab] handle_assfixer_check_done: ignored %s", _silent_err, exc_info=False)

    _refresh_main_window_status(dialog)


def run_assfixer_repair(dialog) -> None:
    from ui.dialogs.assfixer_confirm import AssfixerConfirmDialog
    accent = dialog.settings.value("accent_color", "#C06C84")
    bg = dialog.settings.value("background_color", "#111318")
    confirm_dlg = AssfixerConfirmDialog(parent=dialog, accent_color=accent, bg_color=bg)
    if confirm_dlg.exec() != AssfixerConfirmDialog.DialogCode.Accepted:
        return

    _stop_assfixer_blink(dialog)
    dialog.assfixer_repair_btn.setEnabled(False)
    dialog.assfixer_status_lbl.setText("Repairing and synchronizing config...")
    dialog.assfixer_status_lbl.setStyleSheet("color: #7aa2f7; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
    dialog.assfixer_status_lbl.show()

    def _target():
        try:
            from utils.assfixer import repair_and_sync_config, has_config_backup
            success, msg, bak_path = repair_and_sync_config(online=True)
            has_bak = has_config_backup()
            res = (success, msg, has_bak)
        except Exception as e:
            res = (False, f"Repair error: {e}", False)
        dialog.assfixer_repair_done_signal.emit(res)

    t = threading.Thread(target=_target, daemon=True)
    t.start()


def handle_assfixer_repair_done(dialog, result) -> None:
    success, msg, has_bak = result
    dialog.assfixer_restore_btn.setEnabled(has_bak)
    if success:
        _stop_assfixer_blink(dialog)
        dialog.assfixer_repair_btn.hide()
        dialog.assfixer_status_lbl.setText(f"[OK] {msg}")
        dialog.assfixer_status_lbl.setStyleSheet("color: #9ece6a; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
        try:
            from utils import assfixer
            assfixer.boot_status = "optimal"
            assfixer.boot_issues = []
        except Exception as _silent_err:
            logger.debug("[health_tab] handle_assfixer_repair_done: ignored %s", _silent_err, exc_info=False)
        _refresh_main_window_status(dialog)
        ThemedMessageBox.information(dialog, "ASSfixer", msg)
    else:
        dialog.assfixer_repair_btn.setEnabled(True)
        dialog.assfixer_repair_btn.show()
        _start_assfixer_blink(dialog)
        dialog.assfixer_status_lbl.setText(f"[FAIL] {msg}")
        dialog.assfixer_status_lbl.setStyleSheet("color: #f7768e; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
        ThemedMessageBox.warning(dialog, "ASSfixer", msg)


def run_assfixer_restore(dialog) -> None:
    reply = ThemedMessageBox.question(
        dialog,
        "Restore Config Backup",
        "Are you sure you want to restore the latest config backup?\nThis will overwrite current config.yaml.",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if reply != ThemedMessageBox.StandardButton.Yes:
        return

    try:
        from utils.assfixer import restore_config_backup, has_config_backup
        success, msg, bak_path = restore_config_backup()
        dialog.assfixer_restore_btn.setEnabled(has_config_backup())
        if success:
            dialog.assfixer_status_lbl.setText(f"[OK] {msg}")
            dialog.assfixer_status_lbl.setStyleSheet("color: #9ece6a; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
            dialog.assfixer_status_lbl.show()
            ThemedMessageBox.information(dialog, "Backup Restored", msg)
        else:
            dialog.assfixer_status_lbl.setText(f"[FAIL] {msg}")
            dialog.assfixer_status_lbl.setStyleSheet("color: #f7768e; font-size: 8.5pt; margin-top: 2px; border: none; background: transparent;")
            dialog.assfixer_status_lbl.show()
            ThemedMessageBox.warning(dialog, "Restore Failed", msg)

    except Exception as e:
        ThemedMessageBox.critical(dialog, "Restore Error", str(e))


def _launch_terminal_and_quit_app(dialog, cmd: list) -> bool:
    """Launch terminal command and gracefully quit ASSella."""
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    launched = dialog._launch_terminal_command(cmd, os.path.expanduser("~"))
    if launched:
        QTimer.singleShot(600, QApplication.instance().quit)
        return True
    return False


def _slssteam_config_path() -> Path:
    """The SLSsteam config.yaml the user has to back up."""
    try:
        from utils.yaml_config_manager import get_user_config_path
        return get_user_config_path()
    except Exception as e:
        logger.warning("Could not resolve the SLSsteam config path: %s", e)
        from utils.assfixer import DEFAULT_CONFIG_PATH
        return DEFAULT_CONFIG_PATH


def _backup_slssteam_config(config_path: Path) -> Tuple[bool, str]:
    """Copy config.yaml next to itself; the Health tab can restore it later.

    Returns ``(ok, backup_path)``; the path is empty when there was nothing
    to copy.
    """
    if not config_path.exists():
        return True, ""
    try:
        from utils.assfixer import make_backup_with_rotation
        backup = make_backup_with_rotation(config_path)
    except Exception as e:
        logger.error("Could not back up %s: %s", config_path, e)
        return False, f"Could not back up {config_path}: {e}"
    return True, str(backup)


def _confirm_slssteam_backup(dialog, installer: str = "Headcrab") -> Tuple[bool, str]:
    """Warn that the installer rewrites config.yaml, and offer the backup."""
    config_path = _slssteam_config_path()

    if installer == "smallcrab":
        msg = (
            "Headcrab - the installer smallcrab is forked from - rewrites the SLSsteam "
            "configuration when it installs, and smallcrab patches the same Steam files.\n\n"
            f"Config file:\n{config_path}\n\n"
            "Back it up first if you keep custom settings there. ASSella can make the copy "
            "for you and restore it later from Health -> SLS Config -> Restore Backup."
        )
    else:
        msg = (
            "Headcrab rewrites the SLSsteam configuration when it installs.\n\n"
            f"Config file:\n{config_path}\n\n"
            "Back it up first if you keep custom settings there. ASSella can make the copy "
            "for you and restore it later from Health -> SLS Config -> Restore Backup."
        )

    choice = ThemedMessageBox.choices(
        dialog,
        "Back Up Your SLSsteam Config",
        msg,
        [
            ("Back Up Now", "backup"),
            ("Continue Without Backup", "skip"),
            ("Cancel", "cancel"),
        ],
        default="backup",
        severity="warning",
    )

    if choice == "cancel":
        return False, ""
    if choice != "backup":
        return True, ""

    ok, backup_path = _backup_slssteam_config(config_path)
    if not ok:
        ThemedMessageBox.warning(dialog, "Backup Failed", backup_path)
        return True, ""
    if not backup_path:
        return True, ""
    return True, f"\n\nBackup created: {backup_path}"


def on_h3adcrab_clicked(dialog) -> None:
    """Prompt user with Headcrab mirror options and execute selected script in terminal."""
    proceed, backup_note = _confirm_slssteam_backup(dialog, installer="Headcrab")
    if not proceed:
        return

    choice = ThemedMessageBox.choices(
        dialog,
        "Run Headcrab",
        "Choose an installation script source to run in terminal:\n\n"
        "Option 1: Primary mirror (Cloudflare Pages)\n"
        "curl -fsSL headcrab.pages.dev | bash\n\n"
        "Option 2: Alternative mirror (runn.i.ng / GitHub)\n"
        'curl -fsSL "https://runn.i.ng/Deadboy666/h3adcr-b/refs/heads/main/headcrab.sh" | bash\n\n'
        "A terminal window will open and ASSella will close so Headcrab can safely configure SLSsteam without file conflicts."
        + backup_note,
        [
            ("Option 1 (Cloudflare)", "opt1"),
            ("Option 2 (runn.i.ng)", "opt2"),
            ("Cancel", "cancel"),
        ],
        default="opt1",
    )
    if choice == "opt1":
        cmd = ["bash", "-c", "curl -fsSL headcrab.pages.dev | bash; echo; echo '--- Done. Press Enter to close ---'; read _"]
        _launch_terminal_and_quit_app(dialog, cmd)
    elif choice == "opt2":
        cmd = ["bash", "-c", 'curl -fsSL "https://runn.i.ng/Deadboy666/h3adcr-b/refs/heads/main/headcrab.sh" | bash; echo; echo \'--- Done. Press Enter to close ---\'; read _']
        _launch_terminal_and_quit_app(dialog, cmd)


def on_r3set_crab_clicked(dialog) -> None:
    """Confirm and run reset2vanilla script in terminal without emojis."""
    reply = ThemedMessageBox.question(
        dialog,
        "Reset Steam to Vanilla",
        "This will uninstall SLSsteam and Headcrab, and put Steam client back to original.\n"
        "You will not lose the games you added.\n\n"
        "A terminal window will open and ASSella will close to allow the reset process to run.\n\n"
        "Do you want to proceed?",
        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        ThemedMessageBox.StandardButton.No,
    )
    if reply == ThemedMessageBox.StandardButton.Yes:
        cmd = ["bash", "-c", 'curl -fsSL "https://raw.githubusercontent.com/Deadboy666/h3adcr-b-modul3s/refs/heads/main/reset2vanilla.sh" | bash; echo; echo \'--- Done. Press Enter to close ---\'; read _']
        _launch_terminal_and_quit_app(dialog, cmd)


# ── Steam updates (steam.cfg) ───────────────────────────────────────────

def refresh_steam_updates_control(dialog) -> None:
    """Show the live state of the steam.cfg update block in the Health tab."""
    btn = getattr(dialog, "health_steam_updates_btn", None)
    lbl = getattr(dialog, "health_steam_updates_lbl", None)
    if btn is None:
        return

    from utils.steam_updates import are_steam_updates_blocked, find_steam_cfg, target_steam_cfg

    blocked = are_steam_updates_blocked()
    existing = find_steam_cfg()
    path = existing if existing is not None else target_steam_cfg()

    if blocked:
        btn.setText("Enable Steam Updates")
    else:
        btn.setText("Disable Steam Updates")

    if lbl is not None:
        lbl.setText("Steam need restart after changes.")

    btn.setToolTip(
        f"Toggles {path}\n"
        "Steam reads steam.cfg when it starts, so the change applies on the next Steam start."
    )


def on_steam_updates_clicked(dialog) -> None:
    """Create or remove steam.cfg, so Steam can (or cannot) update itself."""
    from utils.steam_updates import are_steam_updates_blocked, set_steam_updates_blocked

    blocked = are_steam_updates_blocked()

    if blocked:
        reply = ThemedMessageBox.question(
            dialog,
            "Enable Steam Updates",
            "Enabling Steam updates is NOT recommended!\n\n"
            "Allowing Steam to update itself may overwrite the launcher patches and cause SLSsteam to become incompatible or stop working.\n\n"
            "Make sure you are aware of this before proceeding!\n\n"
            "Are you sure you want to enable Steam updates?",
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        )
        if reply != ThemedMessageBox.StandardButton.Yes:
            return

    ok, message = set_steam_updates_blocked(not blocked)

    refresh_steam_updates_control(dialog)
    _refresh_main_window_status(dialog)

    if not ok:
        ThemedMessageBox.critical(dialog, "Steam Updates", message)
        return

    ThemedMessageBox.information(
        dialog,
        "Steam Updates",
        message + "\n\nSteam reads steam.cfg when it starts - restart Steam for this to take effect.",
    )


def _refresh_main_window_status(dialog) -> None:
    """Let the status visor show the new Steam Updates state right away."""
    main_window = getattr(dialog, "main_window", None)
    if main_window is None or not hasattr(main_window, "refresh_system_status"):
        return
    try:
        main_window.refresh_system_status()
    except Exception as e:
        logger.warning("Could not refresh the main window status: %s", e)


# ── smallcrab ───────────────────────────────────────────────────────────

SMALLCRAB_URL = "https://raw.githubusercontent.com/niwia/smallcrab/main/smallcrab.sh"


def _confirm_smallcrab(dialog, backup_note: str = "") -> bool:
    """Explain what smallcrab does, then ask whether to run it."""
    choice = ThemedMessageBox.choices(
        dialog,
        "Run smallcrab",
        "smallcrab is an experimental fork of Headcrab.\n\n"
        "What it does:\n"
        "  - Patches your Steam client so SLSsteam loads.\n"
        "  - Does not downgrade or update Steam.\n"
        "  - Does not edit your configs.\n\n"
        "It is recommended that you only run this if you know what this does.\n\n"
        "The script may also ask to create steam.cfg, which stops Steam from updating "
        "itself. You can undo that with the Steam Updates button in this tab.\n\n"
        "A terminal window will open and ASSella will close, the same as the h3adcrab "
        "button." + backup_note,
        [
            ("Run smallcrab", "run"),
            ("Cancel", "cancel"),
        ],
        default="run",
        severity="warning",
    )
    return choice == "run"


def on_smallcrab_clicked(dialog) -> None:
    """smallcrab installer is temporarily disabled."""
    return

