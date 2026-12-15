"""Settings subtab for Stealth proxy and VPN routing."""

import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ui.dialogs.themed_file_dialog import ThemedFileDialog
from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.sizes import size_control
from utils.helpers import create_checkbox_setting
from utils.kuroko import (
    StealthPoolManager,
    WireguardProfileManager,
    get_endpoint_scores,
    safe_settings_string_list,
    test_and_benchmark_endpoint,
)
from utils.main_thread import post_to_main_thread
from utils.paths import Paths
from utils.task_runner import TaskRunner

logger = logging.getLogger(__name__)

_safe_string_list = safe_settings_string_list


def _colored_svg_icon(path: Path, color: str, size: int = 14, disabled_color: Optional[str] = "rgba(255, 255, 255, 0.3)") -> QIcon:
    """Render an SVG with currentColor replaced by the given color string, supporting disabled state."""
    try:
        if not path or not path.exists():
            return QIcon()
        svg_str = path.read_text(encoding="utf-8")
        icon = QIcon()
        recolored = svg_str.replace("currentColor", color)
        renderer = QSvgRenderer(recolored.encode("utf-8"))
        if renderer.isValid():
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.GlobalColor.transparent)
            p = QPainter(pixmap)
            renderer.render(p)
            p.end()
            icon.addPixmap(pixmap, QIcon.Mode.Normal)
        if disabled_color:
            recolored_dis = svg_str.replace("currentColor", disabled_color)
            renderer_dis = QSvgRenderer(recolored_dis.encode("utf-8"))
            if renderer_dis.isValid():
                pixmap_dis = QPixmap(size, size)
                pixmap_dis.fill(Qt.GlobalColor.transparent)
                p = QPainter(pixmap_dis)
                renderer_dis.render(p)
                p.end()
                icon.addPixmap(pixmap_dis, QIcon.Mode.Disabled)
        return icon
    except Exception:
        return QIcon()


def _extract_ip_summary(exit_label: str) -> str:
    """Extract a concise IP and country code from exit label (e.g. '104.28.1.1 (US)')."""
    if not exit_label:
        return ""
    m = re.match(r"^([a-fA-F0-9\.:]+)\s*(?:\(.*?\b([A-Z]{2})\b.*?\))?", exit_label.strip())
    if m and m.group(1):
        ip = m.group(1)
        country = m.group(2)
        return f"{ip} ({country})" if country else ip
    return exit_label.split(" - ")[0].strip()[:24]


def _scrolled(page: QWidget) -> QScrollArea:
    """Wrap a settings page in a transparent scroll area."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setFrameShape(QScrollArea.Shape.NoFrame)
    area.setStyleSheet("QScrollArea { border: none; background: transparent; }")
    area.setWidget(page)
    return area


def create_stealth_subtab(dialog) -> QWidget:
    """Create the dedicated Stealth settings subtab inside Downloads."""
    widget = QWidget()
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(0, 8, 0, 0)
    layout.setSpacing(12)

    accent_color = getattr(dialog, "accent_color", "#89B4FA")

    # Surface polarity for the white-tint literals below (same alphas on
    # dark themes, dark ink/tints on light ones).
    from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

    _bg = str(dialog.settings.value("background_color", "#141416"))
    _ov = surface_overlay_rgb(_bg)
    _ink = get_best_foreground_color(_bg, dark_color="#121214", light_color="#FFFFFF")

    # Task runner for non-blocking network verification
    if not hasattr(dialog, "_stealth_task_runner") or dialog._stealth_task_runner is None:
        dialog._stealth_task_runner = TaskRunner(dialog)

    def _download_active() -> bool:
        """True while a download job owns the task manager (benchmarks would compete)."""
        mw = getattr(dialog, "main_window", None)
        if not mw and hasattr(dialog, "parent") and callable(dialog.parent):
            mw = dialog.parent()
        tm = getattr(mw, "task_manager", None) if mw else None
        return bool(tm is not None and getattr(tm, "is_processing", False))

    def _trigger_visor_refresh():
        try:
            mw = getattr(dialog, "main_window", None)
            if not mw and hasattr(dialog, "parent") and callable(dialog.parent):
                mw = dialog.parent()
            if mw:
                if hasattr(mw, "_collect_system_status"):
                    mw._collect_system_status()
                if hasattr(mw, "refresh_system_status_now"):
                    mw.refresh_system_status_now()
                elif hasattr(mw, "refresh_system_status"):
                    mw.refresh_system_status()
        except Exception as e:
            logger.debug(f"[StealthTab] Error refreshing visor: {e}")

    # Hidden/internal line edit to preserve legacy setting getters
    dialog.stealth_proxy_wg_edit = QLineEdit()
    dialog.stealth_proxy_wg_edit.setVisible(False)
    dialog.stealth_proxy_wg_edit.setText(dialog.settings.value("stealth_proxy_wg_path", "", type=str))

    # Single-mode mutually exclusive radio button group
    single_mode_group = QButtonGroup(dialog)
    single_mode_group.setExclusive(True)

    # In-memory candidate row registry for Benchmark All: cand_id -> {"btn": btn, "ip_lbl": ip_lbl}
    candidate_row_widgets = {}

    # =========================================================================
    # CARD 1: Stealth Routing (Master Switches + Options + Benchmark)
    # =========================================================================
    card_routing, card_routing_layout = dialog._create_card_frame("")
    card_routing_layout.setSpacing(10)

    # Header Row
    routing_hdr = QHBoxLayout()
    routing_hdr.setContentsMargins(0, 0, 0, 0)
    routing_title = QLabel("Stealth Routing (beta)")
    routing_title.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {accent_color}; border: none; background: transparent;")
    routing_hdr.addWidget(routing_title)
    routing_hdr.addStretch()
    card_routing_layout.addLayout(routing_hdr)

    # Master Toggle (The on/off switch for the entire stealth pipeline)
    dialog.enable_stealth_proxy_checkbox = create_checkbox_setting(
        "Route Depot Downloads Through Proxy / VPN",
        "enable_stealth_proxy",
        False,
        dialog,
        "Routes DepotDownloader through an encrypted tunnel or proxy. Stops downloads immediately if disconnected.",
    )
    card_routing_layout.addWidget(dialog.enable_stealth_proxy_checkbox)

    # Container for sub-options inside Card 1 (disabled/greyscaled when master toggle is off)
    card_sub_options = QWidget()
    card_sub_options_layout = QVBoxLayout(card_sub_options)
    card_sub_options_layout.setContentsMargins(0, 0, 0, 0)
    card_sub_options_layout.setSpacing(10)

    # Multi-Endpoint Rotation Toggle
    dialog.stealth_rotation_checkbox = create_checkbox_setting(
        "Enable Multi-Endpoint Rotation & Auto-Failover",
        "stealth_rotation_enabled",
        False,
        dialog,
        "Pool multiple endpoints (WARP, WireGuard profiles, custom proxies) with automatic dead-peer failover and speed benchmarking.",
    )
    card_sub_options_layout.addWidget(dialog.stealth_rotation_checkbox)

    # Stealth masking scope: which destinations Stealth masks while the
    # master switch above is ON. Defaults mirror
    # utils.kuroko.categories.CATEGORY_SETTINGS exactly.
    mask_scope_title = QLabel("Stealth masking scope")
    mask_scope_title.setStyleSheet(f"font-size: 8.5pt; font-weight: bold; color: {accent_color}; border: none; background: transparent;")
    card_sub_options_layout.addWidget(mask_scope_title)

    dialog.stealth_mask_cdn_checkbox = create_checkbox_setting(
        "Route required CDN fetches through Stealth (fail closed)",
        "stealth_mask_cdn",
        True,
        dialog,
        "CDN fetches and downloads run direct (legacy) when off.",
    )
    card_sub_options_layout.addWidget(dialog.stealth_mask_cdn_checkbox)

    dialog.stealth_mask_live_api_checkbox = create_checkbox_setting(
        "Skip live Steam API (PICS) lookups while Stealth is on",
        "stealth_mask_live_api",
        False,
        dialog,
        "Live Steam API (PICS) lookups are skipped while Stealth is on.",
    )
    card_sub_options_layout.addWidget(dialog.stealth_mask_live_api_checkbox)

    dialog.stealth_mask_third_party_checkbox = create_checkbox_setting(
        "Skip third-party lookups (SteamDB, Hubcap, Store, SteamGridDB) while Stealth is on",
        "stealth_mask_third_party",
        False,
        dialog,
        "Third-party lookups (SteamDB, Hubcap, Store, SteamGridDB) are skipped while Stealth is on.",
    )
    card_sub_options_layout.addWidget(dialog.stealth_mask_third_party_checkbox)

    def _save_mask_scope(key, checked):
        dialog.settings.setValue(key, checked)
        dialog.settings.sync()

    dialog.stealth_mask_cdn_checkbox.toggled.connect(
        lambda checked: _save_mask_scope("stealth_mask_cdn", checked)
    )
    dialog.stealth_mask_live_api_checkbox.toggled.connect(
        lambda checked: _save_mask_scope("stealth_mask_live_api", checked)
    )
    dialog.stealth_mask_third_party_checkbox.toggled.connect(
        lambda checked: _save_mask_scope("stealth_mask_third_party", checked)
    )

    # Benchmark All Container (visible when Rotation is ON)
    benchmark_container = QWidget()
    benchmark_layout = QVBoxLayout(benchmark_container)
    benchmark_layout.setContentsMargins(0, 4, 0, 0)
    benchmark_layout.setSpacing(6)

    benchmark_btn_row = QHBoxLayout()
    benchmark_btn_row.setSpacing(10)

    benchmark_all_btn = QPushButton("Benchmark All")
    benchmark_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    benchmark_all_btn.setFixedHeight(26)
    benchmark_all_btn.setToolTip("Sequentially measures ping & 5 MB burst throughput across all active candidates")
    benchmark_all_btn.setStyleSheet(f"""
        QPushButton {{
            background-color: rgba({_ov}, 0.08);
            border: 1px solid rgba({_ov}, 0.2);
            border-radius: 8px;
            padding: 0 12px;
            color: {_ink};
            font-size: 8pt;
            font-weight: 600;
            height: 26px;
            min-height: 26px;
            max-height: 26px;
        }}
        QPushButton:hover {{
            background-color: rgba({_ov}, 0.16);
            border-color: {accent_color};
        }}
        QPushButton:pressed {{
            background-color: rgba({_ov}, 0.22);
            border-color: {accent_color};
        }}
        QPushButton:focus {{
            border: 2px solid {accent_color};
        }}
        QPushButton:disabled {{
            background-color: rgba({_ov}, 0.04);
            color: rgba({_ov}, 0.35);
            border-color: rgba({_ov}, 0.08);
        }}
    """)
    benchmark_btn_row.addWidget(benchmark_all_btn)

    benchmark_summary_lbl = QLabel("")
    benchmark_summary_lbl.setStyleSheet("font-size: 8.5pt; font-weight: 500; color: #90CAF9;")
    benchmark_summary_lbl.setVisible(False)
    benchmark_btn_row.addWidget(benchmark_summary_lbl, 1)

    benchmark_layout.addLayout(benchmark_btn_row)
    card_sub_options_layout.addWidget(benchmark_container)
    card_routing_layout.addWidget(card_sub_options)
    layout.addWidget(card_routing)

    # Container for all cards below the master card (greyscaled when master toggle is off)
    cards_container = QWidget()
    cards_layout = QVBoxLayout(cards_container)
    cards_layout.setContentsMargins(0, 0, 0, 0)
    cards_layout.setSpacing(12)
    layout.addWidget(cards_container)

    cards_opacity = QGraphicsOpacityEffect(cards_container)
    cards_container.setGraphicsEffect(cards_opacity)

    sub_opacity = QGraphicsOpacityEffect(card_sub_options)
    card_sub_options.setGraphicsEffect(sub_opacity)

    def _sync_master_enabled(enabled: bool):
        card_sub_options.setEnabled(enabled)
        cards_container.setEnabled(enabled)
        if enabled:
            cards_opacity.setOpacity(1.0)
            sub_opacity.setOpacity(1.0)
            cards_opacity.setEnabled(False)
            sub_opacity.setEnabled(False)
        else:
            cards_opacity.setEnabled(True)
            sub_opacity.setEnabled(True)
            cards_opacity.setOpacity(0.35)
            sub_opacity.setOpacity(0.35)

    def _on_master_toggle(enabled: bool):
        dialog.settings.setValue("enable_stealth_proxy", enabled)
        dialog.settings.sync()
        _sync_master_enabled(enabled)
        _trigger_visor_refresh()
        # Actually start/stop tunnels with the toggle: previously enabling
        # stealth mid-session left the first requests to fall back direct
        # while a build kicked off lazily, and disabling left wireproxy
        # processes running until app exit.
        try:
            if enabled:
                from utils.kuroko import warmup_stealth_proxy_async

                warmup_stealth_proxy_async(on_state_changed=_trigger_visor_refresh)
            else:
                from utils.kuroko import stop_stealth_tunnels

                dialog._stealth_task_runner.run(stop_stealth_tunnels)
        except Exception as e:
            logger.debug(f"[StealthTab] Tunnel toggle action failed: {e}")

    dialog.enable_stealth_proxy_checkbox.toggled.connect(_on_master_toggle)

    # Cached endpoint benchmark scores
    init_scores = get_endpoint_scores(dialog.settings)

    # Dynamic Button State Updater (Hubcap style: compact button text with rich tooltips)
    def _update_test_button_state(
        btn: QPushButton,
        state: str,
        exit_label: str = "",
        ping_ms: int = 0,
        speed_mbps: float = 0.0,
        err_msg: str = "",
        ip_lbl: Optional[QLabel] = None,
    ):
        if state == "testing":
            btn.setEnabled(False)
            btn.setText("Testing...")
            btn.setToolTip("Benchmarking latency and 5 MB burst throughput...")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: #3b4261;
                    border: 1px solid #e0af68;
                    border-radius: 8px;
                    padding: 0 6px;
                    color: #e0af68;
                    font-size: 8pt;
                    font-weight: bold;
                    height: 26px;
                    min-height: 26px;
                    max-height: 26px;
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.04);
                    border: 1px solid rgba({_ov}, 0.08);
                    color: rgba({_ov}, 0.35);
                }}
            """)
            if ip_lbl:
                ip_lbl.setText("Testing...")
                ip_lbl.setStyleSheet("color: #e0af68; font-size: 8pt; font-weight: 500; border: none; background: transparent;")
        elif state == "ok":
            btn.setEnabled(True)
            compact_txt = f"OK ({ping_ms} ms)" if ping_ms > 0 else "OK"
            btn.setText(compact_txt)
            tt_lines = []
            if exit_label:
                tt_lines.append(f"Exit: {exit_label}")
            if ping_ms > 0:
                tt_lines.append(f"Latency: {ping_ms} ms")
            if speed_mbps > 0.0:
                tt_lines.append(f"Throughput: {speed_mbps:.1f} Mbps")
            tt_lines.append("\n(Click to re-test)")
            btn.setToolTip("\n".join(tt_lines))
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: #1b5e20;
                    border: 1px solid #4caf50;
                    border-radius: 8px;
                    padding: 0 6px;
                    color: #a5d6a7;
                    font-size: 8pt;
                    font-weight: bold;
                    height: 26px;
                    min-height: 26px;
                    max-height: 26px;
                }}
                QPushButton:hover {{
                    background-color: #2e7d32;
                }}
                QPushButton:focus {{
                    border: 2px solid #4caf50;
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.04);
                    border: 1px solid rgba({_ov}, 0.08);
                    color: rgba({_ov}, 0.35);
                }}
            """)
            if ip_lbl:
                ip_summary = _extract_ip_summary(exit_label)
                ip_lbl.setText(ip_summary)
                ip_lbl.setToolTip(f"Exit IP: {exit_label}")
                ip_lbl.setStyleSheet("color: #81C784; font-size: 8pt; font-weight: 500; border: none; background: transparent;")
        elif state == "error":
            btn.setEnabled(True)
            btn.setText("Failed")
            err = err_msg or "Connection verification failed"
            btn.setToolTip(f"{err}\n\n(Click to retry)")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: #5c1d1d;
                    border: 1px solid #e53935;
                    border-radius: 8px;
                    padding: 0 6px;
                    color: #ef9a9a;
                    font-size: 8pt;
                    font-weight: bold;
                    height: 26px;
                    min-height: 26px;
                    max-height: 26px;
                }}
                QPushButton:hover {{
                    background-color: #7f2626;
                }}
                QPushButton:focus {{
                    border: 2px solid #e53935;
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.04);
                    border: 1px solid rgba({_ov}, 0.08);
                    color: rgba({_ov}, 0.35);
                }}
            """)
            if ip_lbl:
                ip_lbl.setText("")
        else:
            btn.setEnabled(True)
            btn.setText("Test")
            btn.setToolTip("Test connection and benchmark speed")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background-color: rgba({_ov}, 0.08);
                    border: 1px solid rgba({_ov}, 0.18);
                    border-radius: 8px;
                    padding: 0 6px;
                    color: {_ink};
                    font-size: 8pt;
                    font-weight: 500;
                    height: 26px;
                    min-height: 26px;
                    max-height: 26px;
                }}
                QPushButton:hover {{
                    background-color: rgba({_ov}, 0.16);
                    border-color: {accent_color};
                }}
                QPushButton:pressed {{
                    background-color: rgba({_ov}, 0.22);
                    border-color: {accent_color};
                }}
                QPushButton:focus {{
                    border: 2px solid {accent_color};
                }}
                QPushButton:disabled {{
                    background-color: rgba({_ov}, 0.04);
                    border: 1px solid rgba({_ov}, 0.08);
                    color: rgba({_ov}, 0.35);
                }}
            """)
            if ip_lbl:
                ip_lbl.setText("")

    def _apply_cached_score(btn: QPushButton, ip_lbl: Optional[QLabel], score: Optional[dict]):
        if score and score.get("ok"):
            _update_test_button_state(
                btn, "ok", score.get("exit_label", ""), score.get("ping_ms", 0), score.get("speed_mbps", 0.0), ip_lbl=ip_lbl
            )
        else:
            _update_test_button_state(btn, "idle", ip_lbl=ip_lbl)

    # Generic Unified Test Handler
    def _run_unified_test(mode: str, wg_path: str, custom_url: str, test_btn: QPushButton, ip_lbl: Optional[QLabel] = None):
        if _download_active():
            # Benchmarks spawn ephemeral tunnels and burst 5 MB; running one
            # beside a depot download skews both and can starve chunk workers.
            _update_test_button_state(
                test_btn, "error", err_msg="Download in progress — test skipped", ip_lbl=ip_lbl
            )
            return
        _update_test_button_state(test_btn, "testing", ip_lbl=ip_lbl)

        def _done(result):
            if isinstance(result, tuple) and len(result) == 5:
                ok, exit_label, ping_ms, speed_mbps, err_msg = result
                _update_test_button_state(
                    test_btn, "ok" if ok else "error", exit_label, ping_ms, speed_mbps, err_msg, ip_lbl=ip_lbl
                )
            else:
                _update_test_button_state(test_btn, "error", err_msg="Unexpected test result", ip_lbl=ip_lbl)

        worker = dialog._stealth_task_runner.run(
            test_and_benchmark_endpoint, mode, wg_path, custom_url, 6.0, dialog.settings
        )
        worker.finished.connect(_done)
        worker.error.connect(lambda _e: _update_test_button_state(test_btn, "error", err_msg="Test execution failed", ip_lbl=ip_lbl))

    # =========================================================================
    # CARD A: Cloudflare WARP
    # =========================================================================
    card_warp, card_warp_layout = dialog._create_card_frame("")
    card_warp_layout.setSpacing(8)

    warp_hdr = QHBoxLayout()
    warp_hdr.setSpacing(10)

    warp_radio = QRadioButton("Cloudflare WARP (Automatic Userspace VPN)")
    warp_radio.setCursor(Qt.CursorShape.PointingHandCursor)
    warp_radio.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {_ink};")
    single_mode_group.addButton(warp_radio)
    warp_hdr.addWidget(warp_radio)

    warp_check = QCheckBox("Cloudflare WARP (Automatic Userspace VPN)")
    warp_check.setCursor(Qt.CursorShape.PointingHandCursor)
    warp_check.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {_ink};")
    warp_check.setChecked(dialog.settings.value("stealth_pool_warp", True, type=bool))
    warp_check.toggled.connect(lambda c: (dialog.settings.setValue("stealth_pool_warp", c), _trigger_visor_refresh()))
    warp_hdr.addWidget(warp_check)

    warp_hdr.addStretch()

    warp_badge = QLabel("Built-in")
    warp_badge.setStyleSheet("background-color: rgba(129, 199, 132, 0.15); border: 1px solid rgba(129, 199, 132, 0.4); border-radius: 8px; padding: 2px 8px; font-size: 7.5pt; font-weight: bold; color: #81C784;")
    warp_hdr.addWidget(warp_badge)
    card_warp_layout.addLayout(warp_hdr)

    warp_desc = QLabel("Routes through free Cloudflare WARP servers.")
    warp_desc.setWordWrap(True)
    warp_desc.setStyleSheet(f"color: rgba({_ov}, 0.62); font-size: 8.5pt;")
    card_warp_layout.addWidget(warp_desc)

    warp_act_row = QHBoxLayout()
    warp_act_row.setSpacing(8)
    warp_act_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)

    warp_test_btn = QPushButton("Test")
    warp_test_btn.setFixedSize(100, 26)
    warp_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)

    reset_warp_btn = QPushButton("Reset Key")
    reset_warp_btn.setFixedSize(100, 26)
    reset_warp_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    reset_warp_btn.setToolTip("Re-registers a fresh Cloudflare WARP identity if connection stalls or gets rate-limited")
    reset_warp_btn.setStyleSheet(f"""
        QPushButton {{
            background-color: rgba({_ov}, 0.05);
            border: 1px solid rgba({_ov}, 0.15);
            border-radius: 8px;
            padding: 0 8px;
            color: rgba({_ov}, 0.8);
            font-size: 8pt;
            font-weight: 500;
            height: 26px;
            min-height: 26px;
            max-height: 26px;
        }}
        QPushButton:hover {{
            background-color: rgba({_ov}, 0.12);
            border-color: {accent_color};
            color: {_ink};
        }}
        QPushButton:pressed {{
            background-color: rgba({_ov}, 0.18);
            border-color: {accent_color};
            color: {_ink};
        }}
        QPushButton:focus {{
            border: 2px solid {accent_color};
        }}
        QPushButton:disabled {{
            background-color: rgba({_ov}, 0.04);
            border: 1px solid rgba({_ov}, 0.08);
            color: rgba({_ov}, 0.35);
        }}
    """)

    warp_ip_lbl = QLabel("")
    warp_ip_lbl.setFixedHeight(26)
    warp_ip_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
    warp_ip_lbl.setStyleSheet(f"""
        QLabel {{
            color: #81C784;
            font-size: 8pt;
            font-weight: 500;
            border: none;
            background: transparent;
        }}
        QLabel:disabled {{
            color: rgba({_ov}, 0.35);
        }}
    """)

    _apply_cached_score(warp_test_btn, warp_ip_lbl, init_scores.get("warp"))
    warp_test_btn.clicked.connect(lambda: _run_unified_test("warp", "", "", warp_test_btn, warp_ip_lbl))
    warp_act_row.addWidget(warp_test_btn)
    warp_act_row.addWidget(reset_warp_btn)
    warp_act_row.addWidget(warp_ip_lbl)
    warp_act_row.addStretch()
    card_warp_layout.addLayout(warp_act_row)

    def _on_reset_warp():
        reset_warp_btn.setEnabled(False)
        reset_warp_btn.setText("Resetting...")

        def _bg_reset():
            from utils.kuroko import get_or_create_warp_config
            get_or_create_warp_config(force_refresh=True)
            return test_and_benchmark_endpoint("warp", "", "", 6.0, dialog.settings)

        def _on_reset_done(result):
            reset_warp_btn.setEnabled(True)
            reset_warp_btn.setText("Reset Key")
            if isinstance(result, tuple) and len(result) == 5:
                ok, exit_label, ping_ms, speed_mbps, err_msg = result
                _update_test_button_state(warp_test_btn, "ok" if ok else "error", exit_label, ping_ms, speed_mbps, err_msg, ip_lbl=warp_ip_lbl)

        worker = dialog._stealth_task_runner.run(_bg_reset)
        worker.finished.connect(_on_reset_done)
        worker.error.connect(lambda _e: (reset_warp_btn.setEnabled(True), reset_warp_btn.setText("Reset Key")))

    reset_warp_btn.clicked.connect(_on_reset_warp)

    candidate_row_widgets["warp"] = {"btn": warp_test_btn, "ip_lbl": warp_ip_lbl}
    cards_layout.addWidget(card_warp)

    # =========================================================================
    # CARD B: WireGuard
    # =========================================================================
    card_wg, card_wg_layout = dialog._create_card_frame("")
    card_wg_layout.setSpacing(8)

    wg_hdr = QHBoxLayout()
    wg_hdr.setSpacing(10)

    wg_title = QLabel("WireGuard")
    wg_title.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {accent_color}; border: none; background: transparent;")
    wg_hdr.addWidget(wg_title)
    wg_hdr.addStretch()
    card_wg_layout.addLayout(wg_hdr)

    wg_desc = QLabel("Import your VPN/proxy/SOCKS5 config files.")
    wg_desc.setWordWrap(True)
    wg_desc.setStyleSheet(f"color: rgba({_ov}, 0.62); font-size: 8.5pt;")
    card_wg_layout.addWidget(wg_desc)

    # Container for dynamic profiles list
    profiles_container = QWidget()
    profiles_layout = QVBoxLayout(profiles_container)
    profiles_layout.setContentsMargins(0, 0, 0, 0)
    profiles_layout.setSpacing(6)
    card_wg_layout.addWidget(profiles_container)
    cards_layout.addWidget(card_wg)

    # Registry of WG profile row UI elements: filename -> {radio, check, test_btn, ip_lbl}
    profile_row_items = {}

    def _on_add_conf():
        path, _ = ThemedFileDialog.getOpenFileName(
            dialog,
            "Import WireGuard Configuration",
            os.path.expanduser("~"),
            "WireGuard Config (*.conf);;All Files (*)",
        )
        if path:
            imported = WireguardProfileManager.import_profile(path)
            if imported:
                cur_list = _safe_string_list(dialog.settings, "stealth_pool_wg_profiles")
                cur_set = set(str(x) for x in cur_list)
                cur_set.add(imported["filename"])
                dialog.settings.setValue("stealth_pool_wg_profiles", sorted(list(cur_set)))
                _refresh_wg_profiles_ui()
                _trigger_visor_refresh()

    def _on_import_folder():
        folder = ThemedFileDialog.getExistingDirectory(
            dialog,
            "Select Folder with WireGuard Configurations",
            os.path.expanduser("~"),
        )
        if folder and os.path.isdir(folder):
            imported_count = 0
            cur_list = _safe_string_list(dialog.settings, "stealth_pool_wg_profiles")
            cur_set = set(str(x) for x in cur_list)
            for item in sorted(Path(folder).glob("*.conf")):
                if item.is_file():
                    res = WireguardProfileManager.import_profile(str(item.resolve()))
                    if res:
                        cur_set.add(res["filename"])
                        imported_count += 1
            if imported_count > 0:
                dialog.settings.setValue("stealth_pool_wg_profiles", sorted(list(cur_set)))
                _refresh_wg_profiles_ui()
                _trigger_visor_refresh()
                ThemedMessageBox.information(
                    dialog,
                    "Profiles Imported",
                    f"Successfully imported {imported_count} WireGuard configuration(s).",
                )

    def _on_delete_profile(profile_fname: str):
        confirmed = ThemedMessageBox.question(
            dialog,
            "Delete Profile",
            f"Are you sure you want to delete WireGuard configuration '{profile_fname}'?",
        )
        if confirmed:
            WireguardProfileManager.delete_profile(profile_fname)
            # Remove from pool settings
            cur_list = _safe_string_list(dialog.settings, "stealth_pool_wg_profiles")
            cur_set = set(str(x) for x in cur_list)
            cur_set.discard(profile_fname)
            dialog.settings.setValue("stealth_pool_wg_profiles", sorted(list(cur_set)))

            # If active single profile was deleted, fall back to WARP
            if dialog.settings.value("stealth_active_wg_profile", "", type=str) == profile_fname:
                dialog.settings.setValue("stealth_active_wg_profile", "")
                dialog.settings.setValue("stealth_proxy_wg_path", "")
                dialog.settings.setValue("stealth_proxy_mode", "warp")
                warp_radio.setChecked(True)

            _refresh_wg_profiles_ui()
            _trigger_visor_refresh()

    def _refresh_wg_profiles_ui():
        # Clear existing rows and layouts
        for fname, item in list(profile_row_items.items()):
            candidate_row_widgets.pop(f"wg:{fname}", None)
            if "radio" in item and item["radio"]:
                single_mode_group.removeButton(item["radio"])
        while profiles_layout.count() > 0:
            child = profiles_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
            elif child.layout():
                while child.layout().count() > 0:
                    sub = child.layout().takeAt(0)
                    if sub.widget():
                        sub.widget().deleteLater()
        profile_row_items.clear()

        profiles = WireguardProfileManager.list_profiles()
        saved_active = dialog.settings.value("stealth_active_wg_profile", "", type=str).strip()
        pool_wg_set = set(_safe_string_list(dialog.settings, "stealth_pool_wg_profiles"))
        scores = get_endpoint_scores(dialog.settings)
        is_rot = dialog.stealth_rotation_checkbox.isChecked()

        if not profiles:
            empty_lbl = QLabel("No WireGuard profiles imported yet.")
            empty_lbl.setStyleSheet(f"color: rgba({_ov}, 0.4); font-size: 8.5pt; font-style: italic; padding: 4px 6px;")
            profiles_layout.addWidget(empty_lbl)
        else:
            for p in profiles:
                fname = p["filename"]
                fpath = p["path"]

                row_frame = QFrame()
                row_frame.setObjectName("profile_row_frame")
                row_frame.setStyleSheet(f"""
                    QFrame#profile_row_frame {{
                        background-color: rgba({_ov}, 0.025);
                        border: 1px solid rgba({_ov}, 0.07);
                        border-radius: 8px;
                    }}
                """)
                r_lay = QHBoxLayout(row_frame)
                r_lay.setContentsMargins(8, 4, 8, 4)
                r_lay.setSpacing(8)
                r_lay.setAlignment(Qt.AlignmentFlag.AlignVCenter)

                # Single mode Radio
                p_radio = QRadioButton()
                p_radio.setCursor(Qt.CursorShape.PointingHandCursor)
                p_radio.setStyleSheet(f"font-size: 8.5pt; font-weight: 500; color: {_ink};")
                p_radio.setVisible(not is_rot)
                single_mode_group.addButton(p_radio)
                if fname == saved_active and dialog.settings.value("stealth_proxy_mode", "warp", type=str) == "wireguard":
                    p_radio.setChecked(True)

                # Rotation mode Checkbox
                p_check = QCheckBox()
                p_check.setCursor(Qt.CursorShape.PointingHandCursor)
                p_check.setStyleSheet(f"font-size: 8.5pt; font-weight: 500; color: {_ink};")
                p_check.setVisible(is_rot)
                p_check.setChecked(fname in pool_wg_set)

                # Middle-elided label text with full name in tooltip
                fm = p_radio.fontMetrics()
                elided_fname = fm.elidedText(fname, Qt.TextElideMode.ElideMiddle, 200)
                p_radio.setText(elided_fname)
                p_radio.setToolTip(fname)
                p_check.setText(elided_fname)
                p_check.setToolTip(fname)

                r_lay.addWidget(p_radio, 1)
                r_lay.addWidget(p_check, 1)

                # Dynamic Test Button (Hubcap style)
                p_test_btn = QPushButton("Test")
                p_test_btn.setFixedSize(100, 26)
                p_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)

                # Exit IP label
                p_ip_lbl = QLabel("")
                p_ip_lbl.setFixedHeight(26)
                p_ip_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                p_ip_lbl.setStyleSheet(f"""
                    QLabel {{
                        color: #81C784;
                        font-size: 8pt;
                        font-weight: 500;
                        border: none;
                        background: transparent;
                    }}
                    QLabel:disabled {{
                        color: rgba({_ov}, 0.35);
                    }}
                """)
                _apply_cached_score(p_test_btn, p_ip_lbl, scores.get(f"wg:{fname}"))

                r_lay.addWidget(p_test_btn)
                r_lay.addWidget(p_ip_lbl)

                # Delete Button with trash icon
                p_del_btn = QPushButton()
                p_del_btn.setFixedSize(26, 26)
                p_del_btn.setToolTip(f"Remove profile '{fname}'")
                p_del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                bin_icon = _colored_svg_icon(Paths.icon("bin.svg"), "#E57373", 14)
                if not bin_icon.isNull():
                    p_del_btn.setIcon(bin_icon)
                else:
                    p_del_btn.setText("X")
                p_del_btn.setStyleSheet("""
                    QPushButton {
                        background-color: transparent;
                        border: 1px solid rgba(229, 115, 115, 0.35);
                        border-radius: 8px;
                        padding: 0;
                        height: 26px;
                        min-height: 26px;
                        max-height: 26px;
                    }
                    QPushButton:hover {
                        background-color: rgba(229, 115, 115, 0.2);
                        border-color: #E57373;
                    }
                    QPushButton:disabled {
                        background-color: rgba(255, 255, 255, 0.04);
                        border: 1px solid rgba(255, 255, 255, 0.08);
                    }
                """)
                r_lay.addWidget(p_del_btn)

                profiles_layout.addWidget(row_frame)

                # Connect Radio Toggle
                def _make_radio_cb(profile_fname, profile_path):
                    return lambda checked: _on_wg_radio_toggled(profile_fname, profile_path, checked)

                p_radio.toggled.connect(_make_radio_cb(fname, fpath))

                # Connect Checkbox Toggle
                def _make_check_cb(profile_fname):
                    return lambda checked: _on_wg_check_toggled(profile_fname, checked)

                p_check.toggled.connect(_make_check_cb(fname))

                # Connect Test Button
                def _make_test_cb(profile_path, test_btn_widget, ip_lbl_widget):
                    return lambda: _run_unified_test("wireguard", profile_path, "", test_btn_widget, ip_lbl_widget)

                p_test_btn.clicked.connect(_make_test_cb(fpath, p_test_btn, p_ip_lbl))

                # Connect Delete Button
                def _make_del_cb(profile_fname):
                    return lambda: _on_delete_profile(profile_fname)

                p_del_btn.clicked.connect(_make_del_cb(fname))

                profile_row_items[fname] = {
                    "radio": p_radio,
                    "check": p_check,
                    "test_btn": p_test_btn,
                    "ip_lbl": p_ip_lbl,
                }
                candidate_row_widgets[f"wg:{fname}"] = {"btn": p_test_btn, "ip_lbl": p_ip_lbl}

        # Add .conf and Import Folder buttons appear AFTER the last entry
        add_btns_row = QHBoxLayout()
        add_btns_row.setSpacing(8)
        add_btns_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        add_btns_row.addStretch()

        add_conf_btn = QPushButton("+ Add .conf")
        add_conf_btn.setFixedSize(92, 26)
        add_conf_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_conf_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: rgba({_ov}, 0.08);
                border: 1px solid rgba({_ov}, 0.18);
                border-radius: 8px;
                padding: 0 8px;
                color: {_ink};
                font-size: 8pt;
                font-weight: 500;
                height: 26px;
                min-height: 26px;
                max-height: 26px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.16);
                border-color: {accent_color};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.22);
                border-color: {accent_color};
            }}
            QPushButton:focus {{
                border: 2px solid {accent_color};
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.04);
                border: 1px solid rgba({_ov}, 0.08);
                color: rgba({_ov}, 0.35);
            }}
        """)
        add_conf_btn.clicked.connect(_on_add_conf)
        add_btns_row.addWidget(add_conf_btn)

        import_folder_btn = QPushButton("+ Import Folder")
        import_folder_btn.setFixedSize(105, 26)
        import_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        import_folder_btn.setStyleSheet(f"""
            QPushButton {{
                background-color: rgba({_ov}, 0.08);
                border: 1px solid rgba({_ov}, 0.18);
                border-radius: 8px;
                padding: 0 8px;
                color: {_ink};
                font-size: 8pt;
                font-weight: 500;
                height: 26px;
                min-height: 26px;
                max-height: 26px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.16);
                border-color: {accent_color};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.22);
                border-color: {accent_color};
            }}
            QPushButton:focus {{
                border: 2px solid {accent_color};
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.04);
                border: 1px solid rgba({_ov}, 0.08);
                color: rgba({_ov}, 0.35);
            }}
        """)
        import_folder_btn.clicked.connect(_on_import_folder)
        add_btns_row.addWidget(import_folder_btn)

        profiles_layout.addLayout(add_btns_row)

    def _on_wg_radio_toggled(profile_fname: str, profile_path: str, checked: bool):
        if checked:
            dialog.settings.setValue("stealth_proxy_mode", "wireguard")
            dialog.settings.setValue("stealth_active_wg_profile", profile_fname)
            dialog.settings.setValue("stealth_proxy_wg_path", profile_path)
            dialog.settings.sync()
            dialog.stealth_proxy_wg_edit.setText(profile_path)
            _trigger_visor_refresh()

    def _on_wg_check_toggled(profile_fname: str, checked: bool):
        cur_list = _safe_string_list(dialog.settings, "stealth_pool_wg_profiles")
        cur_set = set(str(x) for x in cur_list)
        if checked:
            cur_set.add(profile_fname)
        else:
            cur_set.discard(profile_fname)
        dialog.settings.setValue("stealth_pool_wg_profiles", sorted(list(cur_set)))
        dialog.settings.sync()
        _trigger_visor_refresh()

    # =========================================================================
    # CARD C: Custom Proxy
    # =========================================================================
    card_custom, card_custom_layout = dialog._create_card_frame("")
    card_custom_layout.setSpacing(8)

    custom_hdr = QHBoxLayout()
    custom_hdr.setSpacing(10)

    custom_radio = QRadioButton("Custom Proxy")
    custom_radio.setCursor(Qt.CursorShape.PointingHandCursor)
    custom_radio.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {_ink};")
    single_mode_group.addButton(custom_radio)
    custom_hdr.addWidget(custom_radio)

    custom_check = QCheckBox("Custom Proxy")
    custom_check.setCursor(Qt.CursorShape.PointingHandCursor)
    custom_check.setStyleSheet(f"font-size: 9.5pt; font-weight: bold; color: {_ink};")
    custom_check.setChecked(dialog.settings.value("stealth_pool_custom", False, type=bool))
    custom_check.toggled.connect(lambda c: (dialog.settings.setValue("stealth_pool_custom", c), dialog.settings.sync(), _trigger_visor_refresh()))
    custom_hdr.addWidget(custom_check)

    custom_hdr.addStretch()
    card_custom_layout.addLayout(custom_hdr)

    custom_desc = QLabel("Remote SOCKS5 / HTTP (Tor and SSH)")
    custom_desc.setWordWrap(True)
    custom_desc.setStyleSheet(f"color: rgba({_ov}, 0.62); font-size: 8.5pt;")
    card_custom_layout.addWidget(custom_desc)

    # Left-aligned URL input row
    url_row = QHBoxLayout()
    url_row.setSpacing(8)

    url_lbl = QLabel("Proxy URL:")
    url_lbl.setFixedWidth(70)
    url_lbl.setStyleSheet(f"color: {_ink}; font-size: 8.5pt; font-weight: 500;")
    url_row.addWidget(url_lbl)

    dialog.stealth_proxy_custom_edit = QLineEdit()
    dialog.stealth_proxy_custom_edit.setPlaceholderText("socks5://127.0.0.1:1080 (or socks5://user:pass@host:port)")
    custom_saved_url = dialog.settings.value("stealth_proxy_custom_url", "", type=str)
    dialog.stealth_proxy_custom_edit.setText(custom_saved_url)
    dialog.stealth_proxy_custom_edit.setStyleSheet(f"""
        QLineEdit {{
            background-color: rgba({_ov}, 0.05);
            border: 1px solid rgba({_ov}, 0.15);
            border-radius: 8px;
            padding: 4px 8px;
            color: {_ink};
            font-size: 8.5pt;
        }}
        QLineEdit:focus {{
            border-color: {accent_color};
            background-color: rgba({_ov}, 0.08);
        }}
    """)
    url_row.addWidget(dialog.stealth_proxy_custom_edit, 1)
    card_custom_layout.addLayout(url_row)

    custom_act_row = QHBoxLayout()
    custom_act_row.setSpacing(8)
    custom_act_row.setAlignment(Qt.AlignmentFlag.AlignVCenter)

    custom_test_btn = QPushButton("Test")
    custom_test_btn.setFixedSize(100, 26)
    custom_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)

    custom_ip_lbl = QLabel("")
    custom_ip_lbl.setFixedHeight(26)
    custom_ip_lbl.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
    custom_ip_lbl.setStyleSheet(f"""
        QLabel {{
            color: #81C784;
            font-size: 8pt;
            font-weight: 500;
            border: none;
            background: transparent;
        }}
        QLabel:disabled {{
            color: rgba({_ov}, 0.35);
        }}
    """)
    _apply_cached_score(custom_test_btn, custom_ip_lbl, init_scores.get("custom"))

    custom_test_btn.clicked.connect(
        lambda: _run_unified_test("custom", "", dialog.stealth_proxy_custom_edit.text().strip(), custom_test_btn, custom_ip_lbl)
    )
    custom_act_row.addWidget(custom_test_btn)
    custom_act_row.addWidget(custom_ip_lbl)

    custom_clear_btn = QPushButton()
    custom_clear_btn.setFixedSize(26, 26)
    custom_clear_btn.setToolTip("Clear custom proxy URL")
    custom_clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    bin_icon_custom = _colored_svg_icon(Paths.icon("bin.svg"), "#E57373", 14)
    if not bin_icon_custom.isNull():
        custom_clear_btn.setIcon(bin_icon_custom)
    else:
        custom_clear_btn.setText("X")
    custom_clear_btn.setStyleSheet("""
        QPushButton {
            background-color: transparent;
            border: 1px solid rgba(229, 115, 115, 0.35);
            border-radius: 8px;
            padding: 0;
            height: 26px;
            min-height: 26px;
            max-height: 26px;
        }
        QPushButton:hover {
            background-color: rgba(229, 115, 115, 0.2);
            border-color: #E57373;
        }
        QPushButton:disabled {
            background-color: rgba(255, 255, 255, 0.04);
            border: 1px solid rgba(255, 255, 255, 0.08);
        }
    """)
    custom_clear_btn.clicked.connect(lambda: dialog.stealth_proxy_custom_edit.clear())
    custom_act_row.addWidget(custom_clear_btn)
    custom_act_row.addStretch()
    card_custom_layout.addLayout(custom_act_row)

    candidate_row_widgets["custom"] = {"btn": custom_test_btn, "ip_lbl": custom_ip_lbl}
    cards_layout.addWidget(card_custom)

    def _sync_custom_url_state(url_text: str):
        clean_url = url_text.strip()
        dialog.settings.setValue("stealth_proxy_custom_url", clean_url)
        dialog.settings.sync()
        _trigger_visor_refresh()
        has_url = bool(clean_url)
        custom_check.setEnabled(has_url)
        custom_radio.setEnabled(has_url)
        custom_test_btn.setEnabled(has_url)
        custom_clear_btn.setEnabled(has_url)
        if not has_url:
            custom_check.setToolTip("Enter a proxy URL first to include in rotation")
            custom_radio.setToolTip("Enter a proxy URL first to select this mode")
            if custom_check.isChecked():
                custom_check.setChecked(False)
            if custom_radio.isChecked():
                warp_radio.setChecked(True)
        else:
            custom_check.setToolTip("")
            custom_radio.setToolTip("")

    dialog.stealth_proxy_custom_edit.textChanged.connect(_sync_custom_url_state)
    _sync_custom_url_state(custom_saved_url)

    # Initial Population of WG Profiles
    _refresh_wg_profiles_ui()

    # Radio button selection handler for WARP and Custom
    def _on_warp_radio_toggled(checked):
        if checked:
            dialog.settings.setValue("stealth_proxy_mode", "warp")
            dialog.settings.sync()
            _trigger_visor_refresh()

    def _on_custom_radio_toggled(checked):
        if checked:
            dialog.settings.setValue("stealth_proxy_mode", "custom")
            dialog.settings.sync()
            _trigger_visor_refresh()

    warp_radio.toggled.connect(_on_warp_radio_toggled)
    custom_radio.toggled.connect(_on_custom_radio_toggled)

    # Single Mode Initial Selection
    saved_mode = dialog.settings.value("stealth_proxy_mode", "warp", type=str).lower().strip()
    if saved_mode == "warp":
        warp_radio.setChecked(True)
    elif saved_mode == "custom" and dialog.stealth_proxy_custom_edit.text().strip():
        custom_radio.setChecked(True)
    elif saved_mode == "wireguard":
        active_prof = dialog.settings.value("stealth_active_wg_profile", "", type=str).strip()
        if active_prof in profile_row_items:
            profile_row_items[active_prof]["radio"].setChecked(True)
        else:
            warp_radio.setChecked(True)
    else:
        warp_radio.setChecked(True)

    # Mode Switcher (Single Mode vs Rotation Mode)
    def _update_mode_visibility():
        is_rot = dialog.stealth_rotation_checkbox.isChecked()
        benchmark_container.setVisible(is_rot)

        warp_radio.setVisible(not is_rot)
        warp_check.setVisible(is_rot)

        custom_radio.setVisible(not is_rot)
        custom_check.setVisible(is_rot)

        for p_data in profile_row_items.values():
            if "radio" in p_data and p_data["radio"]:
                p_data["radio"].setVisible(not is_rot)
            if "check" in p_data and p_data["check"]:
                p_data["check"].setVisible(is_rot)

        _trigger_visor_refresh()

    def _on_rotation_toggled(checked: bool):
        dialog.settings.setValue("stealth_rotation_enabled", checked)
        dialog.settings.sync()
        _update_mode_visibility()
        _trigger_visor_refresh()

    dialog.stealth_rotation_checkbox.toggled.connect(_on_rotation_toggled)
    _update_mode_visibility()

    # Benchmark All Handler
    def _on_benchmark_all():
        if _download_active():
            benchmark_summary_lbl.setVisible(True)
            benchmark_summary_lbl.setText("Download in progress — benchmark skipped to avoid competing for bandwidth.")
            benchmark_summary_lbl.setStyleSheet("color: #E57373; font-size: 8.5pt; font-weight: bold;")
            return
        benchmark_all_btn.setEnabled(False)
        benchmark_summary_lbl.setVisible(True)
        benchmark_summary_lbl.setText("Testing candidates sequentially (5 MB burst)...")
        benchmark_summary_lbl.setStyleSheet("color: #90CAF9; font-size: 8.5pt;")

        for entry in candidate_row_widgets.values():
            btn = entry["btn"] if isinstance(entry, dict) else entry
            ip_lbl = entry.get("ip_lbl") if isinstance(entry, dict) else None
            if btn:
                btn.setEnabled(False)
                btn.setText("Waiting...")
                btn.setStyleSheet("""
                    QPushButton {
                        background-color: rgba(255, 255, 255, 0.04);
                        border: 1px solid rgba(255, 255, 255, 0.1);
                        border-radius: 8px;
                        padding: 0 6px;
                        color: #B0BEC5;
                        font-size: 8pt;
                        height: 26px;
                        min-height: 26px;
                        max-height: 26px;
                    }
                """)
            if ip_lbl:
                ip_lbl.setText("")

        def _progress_cb(cand_id, ok, exit_label, ping_ms, speed_mbps, msg):
            def _update_row():
                entry = candidate_row_widgets.get(cand_id)
                if entry:
                    btn = entry["btn"] if isinstance(entry, dict) else entry
                    ip_lbl = entry.get("ip_lbl") if isinstance(entry, dict) else None
                    _update_test_button_state(btn, "ok" if ok else "error", exit_label, ping_ms, speed_mbps, msg, ip_lbl=ip_lbl)
            post_to_main_thread(_update_row)

        def _done_all(results):
            benchmark_all_btn.setEnabled(True)
            for entry in candidate_row_widgets.values():
                btn = entry["btn"] if isinstance(entry, dict) else entry
                if btn:
                    btn.setEnabled(True)
            if isinstance(results, list) and results:
                successful = [r for r in results if r.get("ok")]
                if successful:
                    fastest = successful[0]
                    f_name = fastest.get("name", "Fastest")
                    f_speed = fastest.get("speed_mbps", 0.0)
                    f_ping = fastest.get("ping_ms", 0)
                    benchmark_summary_lbl.setText(f"Benchmark complete. Fastest: {f_name} ({f_speed} Mbps, {f_ping} ms)")
                    benchmark_summary_lbl.setStyleSheet("color: #81C784; font-size: 8.5pt; font-weight: bold;")
                else:
                    benchmark_summary_lbl.setText("All benchmarked endpoints failed connectivity verification.")
                    benchmark_summary_lbl.setStyleSheet("color: #E57373; font-size: 8.5pt; font-weight: bold;")
            else:
                benchmark_summary_lbl.setText("Benchmark finished.")

        worker = dialog._stealth_task_runner.run(
            StealthPoolManager.benchmark_all_candidates, dialog.settings, _progress_cb
        )
        worker.finished.connect(_done_all)
        worker.error.connect(lambda _e: (benchmark_all_btn.setEnabled(True), benchmark_summary_lbl.setText("Benchmark encountered an error.")))

    benchmark_all_btn.clicked.connect(_on_benchmark_all)

    # Initialize master toggle enabled sync
    _sync_master_enabled(dialog.enable_stealth_proxy_checkbox.isChecked())

    layout.addStretch()
    return _scrolled(widget)


# Backward compatibility alias
create_stealth_tab = create_stealth_subtab

