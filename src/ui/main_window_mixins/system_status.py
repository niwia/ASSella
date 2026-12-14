import logging
import os
import re
import threading
import time

from PyQt6.QtCore import Q_ARG, QMetaObject, QRectF, Qt, pyqtSlot
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from utils.task_runner import TaskRunner
from utils.version import app_version

logger = logging.getLogger(__name__)


class _StatusDot(QWidget):
    """Tiny decorative semantic ring beside a Home status name.

    Painted rather than styled so it stays a crisp circle at any DPI and
    never participates in clicks or focus: the neighbouring name label
    keeps the whole tooltip/click behaviour.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._color = QColor("#888888")
        self.setFixedSize(6, 6)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName("")

    def set_color(self, color) -> None:
        color = QColor(color)
        if color.isValid() and color != self._color:
            self._color = color
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # Small hollow ring in the status colour (never filled): the
            # centre stays transparent so the dot reads as an outline
            # marker beside every strip name, whatever the state.
            pen_width = 1.5
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(self._color, pen_width))
            inset = pen_width / 2.0
            painter.drawEllipse(
                QRectF(
                    inset,
                    inset,
                    float(self.width()) - pen_width,
                    float(self.height()) - pen_width,
                )
            )
        finally:
            painter.end()


class MainWindowSystemStatusMixin:
    """Mixin handling system status telemetry, Hubcap stats and SteamDB status."""

    def check_steam_updates_blocked(self) -> bool:
        """Check if steam updates are blocked via steam.cfg."""
        from utils.steam_updates import are_steam_updates_blocked
        return are_steam_updates_blocked()

    def _get_status_style(self, state: str) -> str:
        """
        Returns the stylesheet string for bottom visor status values
        using theme-harmonized semantic colors.
        """
        accent_color = self.settings.value("accent_color", "#C06C84", type=str)
        from utils.color_utils import get_semantic_colors
        sem_colors = get_semantic_colors(accent_color)

        color_map = {
            "success": sem_colors["success"],
            "warning": sem_colors["warning"],
            "error": sem_colors["error"],
            "info": sem_colors["info"],
            "neutral": "#888888",
        }

        c = color_map.get(state.lower(), "#888888")
        # Semantic colours are M3 pastels tuned for dark surfaces; on a
        # light canvas they vanish. Nudge toward black/white until they
        # pass AA on the actual background (unchanged on dark themes).
        try:
            from PyQt6.QtGui import QColor

            from ui.theme import _readable_on

            bg_hex = str(getattr(self, "background_color", None) or "")
            if not bg_hex:
                bg_hex = str(self.settings.value("background_color", "#111318", type=str) or "#111318")
            bg_color = QColor(bg_hex)
            if not bg_color.isValid():
                bg_color = QColor("#111318")
            ink_color = QColor(c)
            if ink_color.isValid():
                c = _readable_on(ink_color, bg_color, 4.5).name()
        except Exception:
            logger.debug("Could not adjust status text contrast", exc_info=True)
        return f"color: {c} !important; font-size: 11px; font-weight: 600; border: none; background: transparent;"

    # -- Shell chrome (persistent header + slim Home status summary) -------
    # Built once by _install_shell_chrome() at the end of _setup_ui, after
    # every existing widget exists. _sync_shell_chrome() is cheap and only
    # flips checked/visibility state; stylesheets are applied by
    # _apply_shell_chrome_style() (cached on the bg/accent pair) which the
    # old titlebar's update_style() re-invokes on a theme refresh.

    def _shell_tokens(self):
        bg = str(getattr(self, "background_color", None) or "")
        accent = str(getattr(self, "accent_color", None) or "")
        settings = getattr(self, "settings", None)
        try:
            if not bg and settings is not None:
                bg = str(settings.value("background_color", "#111318", type=str) or "#111318")
            if not accent and settings is not None:
                accent = str(settings.value("accent_color", "#C06C84", type=str) or "#C06C84")
        except Exception:
            logger.debug("Could not read shell theme settings", exc_info=True)
        bg = bg or "#111318"
        accent = accent or "#C06C84"
        from utils.color_utils import get_raised_surface_tokens, surface_overlay_rgb

        return bg, accent, surface_overlay_rgb(bg), get_raised_surface_tokens(bg)

    def _install_shell_chrome(self) -> None:
        """Wire the single titlebar's tabs and flatten the Home status strip.

        Idempotent: a second call only re-syncs navigation state. The
        BottomTitleBar already hosts the Home/Health/Library/Settings/
        Downloads tabs (no wordmark, no duplicated Steam label); this only
        hides its legacy nav icons and restructures the dashboard.
        """
        if getattr(self, "_shell_chrome_installed", False):
            self._sync_shell_chrome()
            return

        titlebar = getattr(self, "bottom_titlebar", None)
        if titlebar is not None and hasattr(titlebar, "set_shell_navigation_hidden"):
            try:
                titlebar.set_shell_navigation_hidden(True)
            except Exception as e:
                logger.debug(f"[Shell] Titlebar nav hide skipped: {e}")
        # Compat refs for callers/tests that addressed the titlebar tabs
        # through the main window.
        if titlebar is not None:
            for attr in (
                "shell_home_button",
                "shell_health_button",
                "shell_library_button",
                "shell_settings_button",
                "shell_downloads_button",
                "shell_tab_group",
            ):
                value = getattr(titlebar, attr, None)
                if value is not None:
                    setattr(self, attr, value)

        dashboard = getattr(self, "dashboard_widget", None)
        if dashboard is not None:
            try:
                self._install_shell_dashboard_summary(dashboard)
            except Exception as e:
                logger.debug(f"[Shell] Dashboard summary install skipped: {e}")

        self._shell_chrome_installed = True
        self._apply_shell_chrome_style(force=True)
        self._sync_shell_chrome()

    def _on_shell_downloads_toggled(self, _checked: bool = False) -> None:
        self._sync_shell_chrome()

    def _install_shell_dashboard_summary(self, dashboard) -> None:
        # One flat status strip at the bottom of Home (below the lists,
        # above the separate active-download bar): compact coloured
        # name:value items synced live from the existing value widgets.
        # No expand toggle, no stacked details, and no Library/SteamDB
        # (previous preference) — those value widgets stay alive hidden.
        if getattr(self, "_shell_dashboard_restructured", False):
            return
        layout = getattr(self, "layout", None)
        bottom_widget = getattr(self, "bottom_widget", None)
        if layout is not None and bottom_widget is not None:
            parent_layout = dashboard.parentWidget().layout() if dashboard.parentWidget() else None
            if parent_layout is not None:
                parent_layout.removeWidget(dashboard)
            index = layout.indexOf(bottom_widget)
            if index >= 0:
                layout.insertWidget(index + 1, dashboard, 0)
            else:
                layout.addWidget(dashboard, 0)

        dash_layout = dashboard.layout()
        if dash_layout is None:
            dash_layout = QVBoxLayout(dashboard)

        def _clear_layout(sub):
            while sub.count():
                item = sub.takeAt(0)
                if item is None:
                    continue
                if item.widget() is not None:
                    continue
                sub_layout = item.layout()
                if sub_layout is not None:
                    _clear_layout(sub_layout)
                    try:
                        sub_layout.deleteLater()
                    except Exception:
                        logger.debug("Could not dispose old Visor layout", exc_info=True)

        _clear_layout(dash_layout)
        # Every original caption/value widget stays parented as a live data
        # holder but leaves the layout; hide it so it cannot paint stray
        # text over the strip at its stale geometry.
        for widget in dashboard.findChildren(QWidget):
            widget.hide()

        dash_layout.setContentsMargins(14, 4, 14, 4)
        dash_layout.setSpacing(0)

        strip = QWidget(dashboard)
        strip.setObjectName("shell_status_strip")
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(0, 0, 0, 0)
        # Tight dot-to-name gap; the group gap is an explicit spacer below.
        strip_layout.setSpacing(4)
        # Generous, balanced side space keeps the item group centred.
        strip_layout.addStretch(1)

        # Handlers are void: a mousePressEvent returning the dialog from
        # open_settings/open_health crashes Qt's sip result catcher
        # (TypeError: invalid argument to sipBadCatcherResult()).
        def _open_health():
            fn = getattr(self, "open_health", None)
            if callable(fn):
                fn()
            else:
                self.open_settings(initial_tab="Health")

        def _open(tab):
            def _handler():
                self.open_settings(initial_tab=tab)

            return _handler

        # (kind, object name, accessible name, click handler or None)
        item_defs = [
            ("health", "shell_health_name", "Health status", _open_health),
            ("stealth", "shell_stealth_name", "Stealth status", _open("stealth")),
            ("api", "shell_api_name", "API status", _open("Providers")),
            ("sls", "shell_sls_name", "SLSsteam status", _open_health),
            ("steam", "shell_steam_name", "Steam status", None),
            ("provider", "shell_provider_name", "Provider status", _open("Providers")),
            ("assella", "shell_assella_name", "ASSella update status", None),
        ]
        self._shell_status_items = []
        self.shell_status_labels = {}
        # kind -> tiny semantic dot painted beside the name (never a QLabel,
        # so strip.findChildren(QLabel) still yields only the names).
        self.shell_status_dots = {}
        for index, (kind, object_name, accessible, handler) in enumerate(item_defs):
            dot = _StatusDot(strip)
            dot.setObjectName(f"{object_name}_dot")
            strip_layout.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
            self.shell_status_dots[kind] = dot

            lbl = QLabel("", dashboard)
            lbl.setObjectName(object_name)
            lbl.setAccessibleName(accessible)
            if handler is not None:
                lbl.setCursor(Qt.CursorShape.PointingHandCursor)

                def _press(_event, _h=handler):
                    _h()

                lbl.mousePressEvent = _press
            strip_layout.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            if index != len(item_defs) - 1:
                strip_layout.addSpacing(12)
            self._shell_status_items.append((lbl, kind))
            self.shell_status_labels[kind] = lbl
        strip_layout.addStretch(1)
        dash_layout.addWidget(strip)

        dashboard.setFixedHeight(36)
        dashboard.setVisible(True)

        self.shell_status_strip = strip
        self.shell_status_summary = strip
        self.shell_health_name = self.shell_status_labels.get("health")
        self.shell_stealth_name = self.shell_status_labels.get("stealth")
        self._shell_dashboard_restructured = True

        # QLabel has no textChanged signal, so the strip is repainted only
        # by the explicit _sync_shell_status_strip() calls at the end of
        # every live refresh path (system status, hubcap stats/results,
        # connection checks, theme styling).
        self._sync_shell_status_strip()

    def _sync_shell_status_strip(self) -> None:
        # Coloured names only (Health/Stealth/SLS/Steam/Provider/ASSella):
        # the name takes its live value's semantic colour and the full
        # value lives in the item's tooltip/accessible description. The
        # API item keeps its numeric quota on screen.
        items = getattr(self, "_shell_status_items", None)
        if not items:
            return
        steamdb_container = getattr(self, "steamdb_container", None)
        if steamdb_container is not None:
            steamdb_container.hide()
        # kind -> (value attr, fixed name or None, max API-quota chars,
        #           extra tooltip source attr, caption source attr)
        specs = {
            "health": ("health_status_value", "Health", 24, None, None),
            "stealth": ("stealth_status_value", "Stealth", 24, None, None),
            "api": ("hubcap_api_value", None, 24, None, None),
            "sls": ("slssteam_status_value", "SLS", 24, "sls_status_value", None),
            "steam": ("steam_conn_value", "Steam", 24, None, None),
            "provider": ("hubcap_conn_value", None, 24, None, "hubcap_conn_lbl"),
            "assella": ("assella_status_value", "ASSella", 24, None, None),
        }
        fallback_color = None
        for label, kind in items:
            spec = specs.get(kind)
            if spec is None:
                continue
            value_attr, fixed_name, max_len, extra_attr, caption_attr = spec
            value_widget = getattr(self, value_attr, None)
            if value_widget is None:
                continue
            try:
                raw = re.sub(r"<[^>]+>", "", value_widget.text() or "").strip()
                raw = raw.replace("&nbsp;", " ").strip()
                display = raw.replace("...", "…")
                if len(display) > max_len:
                    display = display[: max_len - 1].rstrip() + "…"
                if kind == "provider":
                    caption = getattr(self, caption_attr, None) if caption_attr else None
                    cap_text = (caption.text() if caption is not None else "") or ""
                    name = cap_text.strip().rstrip(":").strip() or "Provider"
                elif kind == "api":
                    name = "API"
                else:
                    name = fixed_name or kind
                if kind == "api":
                    # The one item that keeps its (numeric) value visible.
                    text = display or "API: …"
                else:
                    text = name
                if label.text() != text:
                    label.setText(text)
                sheet = value_widget.styleSheet() or ""
                match = re.search(r"(color:\s*)(#[0-9a-fA-F]{6})", sheet)
                if match:
                    color = match.group(2)
                else:
                    if fallback_color is None:
                        fallback_color = self._shell_tokens()[3]["ink"]
                    color = fallback_color
                label.setStyleSheet(
                    f"color: {color}; font-size: 11px; font-weight: 600;"
                    " background: transparent; border: none;"
                )
                dot = getattr(self, "shell_status_dots", {}).get(kind)
                if dot is not None:
                    dot.set_color(color)
                if kind == "api":
                    tip_lines = [raw] if raw else ["API"]
                else:
                    tip_lines = [f"{name}: {raw}" if raw else name]
                value_tip = (value_widget.toolTip() or "").strip()
                if value_tip and value_tip != raw:
                    tip_lines.append(value_tip)
                if extra_attr:
                    extra = getattr(self, extra_attr, None)
                    if extra is not None:
                        extra_raw = re.sub(r"<[^>]+>", "", extra.text() or "").strip()
                        if extra_raw:
                            tip_lines.append(f"SLS Config: {extra_raw}")
                        extra_tip = (extra.toolTip() or "").strip()
                        if extra_tip and extra_tip != extra_raw:
                            tip_lines.append(extra_tip)
                label.setToolTip("\n".join(tip_lines))
                label.setAccessibleDescription(f"{name}: {raw}" if raw else name)
            except Exception:
                logger.debug("Could not sync shell status strip item", exc_info=True)

    def _sync_shell_chrome(self, page=None) -> None:
        """Sync titlebar tabs + Home status-strip visibility after navigation."""
        if isinstance(page, bool):
            page = None
        # Cached: re-QSS only when bg/accent actually changed (theme refresh
        # may reach us through _sync instead of the titlebar hook).
        self._apply_shell_chrome_style()
        raw_page = page if page is not None else getattr(self, "_shell_page", "")
        effective = str(raw_page or "home").strip().lower()
        if effective not in ("home", "library", "settings", "health", "downloads"):
            effective = "home"
        if getattr(self, "_downloads_open", False):
            effective = "downloads"

        tabs = {
            "home": getattr(self, "shell_home_button", None),
            "health": getattr(self, "shell_health_button", None),
            "library": getattr(self, "shell_library_button", None),
            "settings": getattr(self, "shell_settings_button", None),
            "downloads": getattr(self, "shell_downloads_button", None),
        }
        # An exclusive group refuses to uncheck its last button, so clear
        # under a relaxed group first.
        group = getattr(self, "shell_tab_group", None)
        if group is not None:
            group.setExclusive(False)
        for btn in tabs.values():
            if btn is not None:
                btn.setChecked(False)
        target = tabs.get(effective)
        if target is not None:
            target.setChecked(True)
        if group is not None:
            group.setExclusive(True)

        dashboard = getattr(self, "dashboard_widget", None)
        if dashboard is not None and getattr(self, "_shell_dashboard_restructured", False):
            dashboard.setVisible(effective == "home")


    def _shell_readable_sheet(self, sheet: str, bg: str) -> str:
        """Same stylesheet with its first hex colour made AA-readable on ``bg``."""
        if not sheet:
            return sheet
        match = re.search(r"(color:\s*)(#[0-9a-fA-F]{6})", sheet)
        if not match:
            return sheet
        try:
            from ui.theme import _readable_on

            bg_color = QColor(bg)
            ink_color = QColor(match.group(2))
            if not bg_color.isValid() or not ink_color.isValid():
                return sheet
            adjusted = _readable_on(ink_color, bg_color, 4.5).name()
            if adjusted.lower() == match.group(2).lower():
                return sheet
            return sheet[: match.start(2)] + adjusted + sheet[match.end(2) :]
        except Exception:
            return sheet

    def _apply_shell_chrome_style(self, force: bool = False) -> None:
        """Apply theme styles to titlebar tabs + status strip, cached by colours."""
        bg, accent, overlay, toks = self._shell_tokens()
        key = (bg, accent)
        if not force and getattr(self, "_shell_style_key", None) == key:
            return
        self._shell_style_key = key
        ink = toks["ink"]
        # Muted ink with guaranteed AA contrast on this canvas (the raw
        # overlay-alpha token can dip below threshold on mid-tone themes).
        muted = toks["ink_muted"]
        try:
            from PyQt6.QtGui import QColor

            from ui.theme import _mix, _readable_on

            _bg_color = QColor(bg)
            if _bg_color.isValid():
                # Subdued inactive labels: quiet ink, still AA on this canvas.
                muted = _readable_on(_mix(_bg_color, QColor(ink), 0.50), _bg_color, 4.5).name()
        except Exception:
            logger.debug("Could not adjust muted shell contrast", exc_info=True)
        if getattr(self, "shell_home_button", None) is None and not getattr(
            self, "_shell_dashboard_restructured", False
        ):
            return

        # Flat tabs: no box/fill for the selection — the checked label
        # takes the accent ink and _ShellTabButton paints a fine,
        # subtly glowing underline; keyboard focus rings in the same
        # paint pass. Ink colours are AA-adjusted on this canvas.
        try:
            from PyQt6.QtGui import QColor as _QC

            from ui.theme import _readable_on as _ro

            _bg_c = _QC(bg)
            _acc_c = _QC(accent)
            accent_ink = (
                _ro(_acc_c, _bg_c, 4.5).name()
                if _bg_c.isValid() and _acc_c.isValid()
                else accent
            )
        except Exception:
            logger.debug("Could not derive accent tab ink", exc_info=True)
            accent_ink = accent
        tab_style = f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 6px;
                color: {muted}; font-size: 13px; font-weight: 500; padding: 5px 12px 6px 12px;
            }}
            QPushButton:hover {{ color: {ink}; background: transparent; }}
            QPushButton:pressed {{ color: {ink}; background: transparent; }}
            QPushButton:focus {{
                color: {ink}; border: none; background: transparent;
            }}
            QPushButton:checked {{
                background: transparent; color: {accent_ink}; font-weight: 600;
            }}
            QPushButton:disabled {{ color: rgba({overlay}, 0.38); }}
        """
        for attr_name in (
            "shell_home_button",
            "shell_health_button",
            "shell_library_button",
            "shell_settings_button",
            "shell_downloads_button",
        ):
            btn = getattr(self, attr_name, None)
            if btn is not None:
                btn.setStyleSheet(tab_style)
                # Cache the accent for the painted underline/focus ring.
                set_accent = getattr(btn, "set_accent", None)
                if callable(set_accent):
                    set_accent(accent)

        dashboard = getattr(self, "dashboard_widget", None)
        if dashboard is not None and getattr(self, "_shell_dashboard_restructured", False):
            dashboard.setStyleSheet(
                f"#dashboard_widget {{ background: transparent; border: none; "
                f"border-top: 1px solid rgba({overlay}, 0.14); margin: 0px; }}"
                "#shell_status_strip { background: transparent; }"
            )
            # Semantic status values keep their hue but must pass AA on the
            # new canvas even before the next status refresh repaints them.
            for _attr in (
                "health_status_value",
                "stealth_status_value",
                "steam_conn_value",
                "slssteam_status_value",
                "sls_status_value",
                "assella_status_value",
                "hubcap_conn_value",
                "steamdb_status_value",
                "steam_updates_value",
            ):
                _widget = getattr(self, _attr, None)
                if _widget is not None:
                    _sheet = _widget.styleSheet()
                    _adjusted = self._shell_readable_sheet(_sheet, bg)
                    if _adjusted != _sheet:
                        _widget.setStyleSheet(_adjusted)
            # Strip items inherit the AA-adjusted value colours/tooltips.
            self._sync_shell_status_strip()

    @pyqtSlot()
    def notify_sls_filewatcher_crashed(self) -> None:
        """Update UI when SLSsteam filewatcher has crashed in Steam."""
        warning_msg = "SLSsteam Filewatcher crashed in Steam . Restart Steam"
        if hasattr(self, "status_pager") and self.status_pager:
            self.status_pager.show_warning(warning_msg, 30)
        elif hasattr(self, "drop_text_label") and self.drop_text_label:
            self.drop_text_label.setText(warning_msg)

        if hasattr(self, "active_game_card") and self.active_game_card:
            self.active_game_card.set_sub_status(warning_msg, is_warning=True)

        self.refresh_system_status_now()

    @pyqtSlot()
    def refresh_system_status(self) -> None:
        """Schedule a refresh of the local Steam/SLS/ASSella status labels.

        The actual work runs in _apply_system_status_refresh(), coalesced to at
        most one pass per second. A bulk update check rebuilds the dashboard
        hundreds of times and every rebuild re-probed the filesystem, which
        starved the event loop exactly when the user is most likely to click
        something.
        """
        if threading.current_thread() is not threading.main_thread():
            if hasattr(self, "refresh_system_status_signal"):
                self.refresh_system_status_signal.emit()
            return

        timer = getattr(self, "_system_status_timer", None)
        if timer is None:
            self._apply_system_status_refresh()
            return
        timer.start()

    def refresh_system_status_now(self) -> None:
        """Refresh the status labels right away, cancelling any pending pass."""
        timer = getattr(self, "_system_status_timer", None)
        if timer is not None:
            timer.stop()
        self._apply_system_status_refresh()

    def _apply_system_status_refresh(self) -> None:
        """Refresh local Stealth, SLS, and ASSella status labels."""
        self._gui_phase = "status refresh"
        try:
            self._collect_system_status()
        finally:
            self._gui_phase = "idle"

    def _collect_system_status(self) -> None:
        """Collect and render the Stealth/SLS/ASSella status labels."""
        if hasattr(self, "stealth_status_value") and self.stealth_status_value:
            from utils.settings import get_settings
            st_settings = get_settings()
            st_enabled = st_settings.value("enable_stealth_proxy", False, type=bool)
            if not st_enabled:
                self.stealth_status_value.setText("Inactive")
                self.stealth_status_value.setStyleSheet(self._get_status_style("neutral"))
                self.stealth_status_value.setToolTip("Stealth proxy is disabled. Click to configure.")
            else:
                from utils.kuroko import (
                    StealthPoolManager,
                    get_stealth_fallback_info,
                    get_stealth_status,
                    get_stealth_warmup_state,
                )
                warm_state = get_stealth_warmup_state()
                stealth_status = get_stealth_status()
                if warm_state == "warming":
                    self.stealth_status_value.setText("Warming...")
                    self.stealth_status_value.setStyleSheet(self._get_status_style("warning"))
                    self.stealth_status_value.setToolTip("Stealth proxy is warming up in the background...")
                elif stealth_status.get("backoff_remaining", 0) > 0:
                    remaining = int(stealth_status["backoff_remaining"]) + 1
                    self.stealth_status_value.setText("Bypassing")
                    self.stealth_status_value.setStyleSheet(self._get_status_style("error"))
                    tip = (
                        f"Stealth proxy failed; requests go direct for the next {remaining}s "
                        "before retrying the tunnel."
                    )
                    if stealth_status.get("last_error"):
                        tip += f"\nLast error: {stealth_status['last_error']}"
                    self.stealth_status_value.setToolTip(tip)
                elif warm_state == "offline":
                    self.stealth_status_value.setText("Offline")
                    self.stealth_status_value.setStyleSheet(self._get_status_style("error"))
                    tip = "Stealth proxy failed to connect. Requests will fall back to direct."
                    if stealth_status.get("last_error"):
                        tip += f"\nLast error: {stealth_status['last_error']}"
                    self.stealth_status_value.setToolTip(tip)
                else:
                    rotation = st_settings.value("stealth_rotation_enabled", False, type=bool)
                    if rotation:
                        candidates = StealthPoolManager.get_pool_candidates(st_settings)
                        st_label = f"Pool ({len(candidates)})" if candidates else "Pool (Empty)"
                    else:
                        mode = st_settings.value("stealth_proxy_mode", "warp", type=str).lower().strip()
                        if mode == "warp":
                            st_label = "WARP"
                        elif mode == "wireguard":
                            st_label = "WireGuard"
                        elif mode == "custom":
                            custom_url = st_settings.value("stealth_proxy_custom_url", "", type=str).strip().lower()
                            if custom_url.startswith("socks5"):
                                st_label = "SOCKS5"
                            elif custom_url.startswith("https://"):
                                st_label = "HTTPS"
                            elif custom_url.startswith("http://"):
                                st_label = "HTTP"
                            else:
                                st_label = "Active"
                        else:
                            st_label = "Active"
                    self.stealth_status_value.setText(st_label)
                    self.stealth_status_value.setStyleSheet(self._get_status_style("success"))
                    st_tip = f"Stealth proxy active ({st_label}). Click to configure."
                    verified_age = stealth_status.get("last_verified_age_s")
                    if verified_age is not None:
                        if verified_age > 180:
                            self.stealth_status_value.setStyleSheet(self._get_status_style("warning"))
                            st_tip += (
                                f"\nTunnel peer last verified {int(verified_age)}s ago — "
                                "may be stale; re-verification runs automatically."
                            )
                        else:
                            st_tip += f"\nTunnel peer verified {int(verified_age)}s ago."
                    fb = get_stealth_fallback_info()
                    if fb.get("count"):
                        st_tip += (
                            f"\n{fb['count']} request(s) fell back to a direct connection. "
                            f"Last: {fb.get('last_error') or 'unknown'}"
                        )
                    self.stealth_status_value.setToolTip(st_tip)

        if hasattr(self, "steam_updates_value") and self.steam_updates_value:
            blocked = self.check_steam_updates_blocked()
            if blocked:
                self.steam_updates_value.setText("Blocked")
                self.steam_updates_value.setStyleSheet(self._get_status_style("success"))
            else:
                self.steam_updates_value.setText("Allowed")
                self.steam_updates_value.setStyleSheet(self._get_status_style("warning"))

        # --- SLS Detection ---
        from ui.dialogs.settings_sls import get_sls_paths

        sls_paths = get_sls_paths()
        sls_detected = sls_paths.get("detected", False)
        _version_file_exists = os.path.exists(sls_paths.get("version_file", "")) if sls_detected else False

        # --- SLS Detection & API Integration ---
        from utils.slssteam_integration import (
            is_sls_filewatcher_dead,
            is_slssteam_process_active,
            is_steam_process_running,
        )
        sls_active = self.settings.value("experimental_acf_independent", False, type=bool) if self.settings else False

        # SLS Config Status (SLS Integration Status)
        if hasattr(self, "sls_lbl") and self.sls_lbl:
            self.sls_lbl.setEnabled(sls_active)
        if hasattr(self, "sls_status_value") and self.sls_status_value:
            self.sls_status_value.setEnabled(True)
            if sls_active:
                self.sls_status_value.setText("Active")
                self.sls_status_value.setStyleSheet(self._get_status_style("success"))
            else:
                self.sls_status_value.setText("Disabled")
                self.sls_status_value.setStyleSheet(self._get_status_style("neutral"))

        # SLSsteam API Status (Active check of process)
        if hasattr(self, "slssteam_lbl") and self.slssteam_lbl:
            self.slssteam_lbl.setEnabled(True)
        if hasattr(self, "slssteam_status_value") and self.slssteam_status_value:
            self.slssteam_status_value.setEnabled(True)
            if sls_active and is_slssteam_process_active():
                self.slssteam_status_value.setText("Online")
                self.slssteam_status_value.setStyleSheet(self._get_status_style("success"))
            else:
                self.slssteam_status_value.setText("Offline")
                self.slssteam_status_value.setStyleSheet(self._get_status_style("error"))

        # Steam Client Process Status
        if hasattr(self, "steam_conn_value") and self.steam_conn_value:
            self.steam_conn_value.setEnabled(True)
            if not is_steam_process_running():
                self.steam_conn_value.setText("Offline")
                self.steam_conn_value.setStyleSheet(self._get_status_style("error"))
                self.steam_conn_value.setToolTip("Steam client is not running.")
            elif is_sls_filewatcher_dead():
                self.steam_conn_value.setText("Restart")
                self.steam_conn_value.setStyleSheet(self._get_status_style("warning"))
                self.steam_conn_value.setToolTip(
                    "Steam: Restart required\n"
                    "• SLSsteam file watcher has crashed in Steam.\n"
                    "• Restart Steam to reload game configs and licenses."
                )
            else:
                from core.steam_helpers import get_installed_steam_client_version
                client_ver = get_installed_steam_client_version()
                disp_text = client_ver if client_ver else "Online"
                self.steam_conn_value.setText(disp_text)
                self.steam_conn_value.setStyleSheet(self._get_status_style("success"))
                self.steam_conn_value.setToolTip(f"Steam client is running (Version: {disp_text}).")

        # Health Visor Status (SLS binary + version + config + SLS API)
        if hasattr(self, "health_status_value") and self.health_status_value:
            try:
                import utils.assfixer as assfixer
                from utils.slssteam_integration import check_slssteam_binary_is_latest
                from utils.visor_health import HealthIssue, evaluate_visor_health

                sls_detected = sls_paths.get("detected", False)
                # cached_only: this runs on the GUI thread and must never wait
                # on the network. The background boot check fills the cache.
                ver_res = check_slssteam_binary_is_latest(cached_only=True)
                ver_status = ver_res.get("status", "error")
                version_ok = (ver_status == "up_to_date")
                extra_issues = []
                if ver_status == "error" or (ver_status == "no_local" and sls_detected):
                    # Error/offline, or a cached "no_local" for a binary that
                    # is detected now: freshness is unverifiable, which is a
                    # terminal Attention — never "Checking..." forever and
                    # never the evaluator's outdated issue. version_ok=True
                    # only suppresses that builtin issue; the extra issue
                    # below carries the finding (and blocks any Good).
                    version_ok = True
                    extra_issues.append(HealthIssue(
                        "sls_version", "SLSsteam version could not be verified",
                    ))

                cfg_boot_status = getattr(assfixer, "boot_status", None)
                config_ok = (cfg_boot_status == "optimal")

                sls_api_enabled = self.settings.value("experimental_acf_independent", False, type=bool) if self.settings else False
                # Only a genuinely pending boot/version check reads as
                # checking; "no_local" with nothing detected is terminal
                # (binary-not-found), with detection it is unverifiable.
                checking = cfg_boot_status in ("checking", None) or (
                    ver_status == "checking" and sls_detected
                )
                # Sample the process state once so the badge cannot disagree
                # with itself if Steam exits between two probe calls.
                steam_running = is_steam_process_running()
                sls_process_active = is_slssteam_process_active()
                watcher_dead = is_sls_filewatcher_dead()

                health = evaluate_visor_health(
                    sls_detected=sls_detected,
                    version_ok=version_ok,
                    config_ok=config_ok,
                    sls_api_enabled=sls_api_enabled,
                    steam_running=steam_running,
                    sls_process_active=sls_process_active,
                    watcher_dead=watcher_dead,
                    checking=checking,
                    version_label=ver_res.get("release_tag", ""),
                    extra_issues=tuple(extra_issues),
                )
                self.health_status_value.setText(health.label)
                self.health_status_value.setStyleSheet(
                    self._get_status_style(
                        "success" if health.state == "good" else
                        "warning" if health.state == "attention" else
                        "neutral"
                    )
                )
                self.health_status_value.setToolTip(health.tooltip)
            except Exception as e:
                logger.debug(f"Error updating Health visor status: {e}")
                # A failed evaluation is not "Checking..." forever and
                # never a false Good: surface it as Attention.
                self.health_status_value.setText("Attention")
                self.health_status_value.setStyleSheet(self._get_status_style("warning"))
                self.health_status_value.setToolTip(
                    "Health: Attention required\n"
                    f"• Health check failed: {e}\n\n"
                    "Click to open Health settings."
                )

        # SteamDB Visor Sync (never probe Byparr HTTP/PID synchronously on GUI thread)
        if hasattr(self, "steamdb_container") and hasattr(self, "steamdb_status_value"):
            try:
                from core.steamdb_scraper import ByparrManager
                has_byparr = ByparrManager.is_available()
                # The Home strip never shows SteamDB (previous preference);
                # the value widget stays updated for non-strip surfaces.
                self.steamdb_container.setVisible(False)
                if has_byparr:
                    is_running = bool(getattr(self, "_byparr_running_cached", False))
                    self._apply_steamdb_visor_running(is_running)

                    import time as _time
                    now = _time.monotonic()
                    last_probe = getattr(self, "_byparr_last_probe", 0.0)
                    if not getattr(self, "_byparr_probe_running", False) and (now - last_probe) >= 15.0:
                        self._byparr_probe_running = True
                        self._byparr_last_probe = now

                        def _probe_byparr():
                            running = False
                            try:
                                running = bool(ByparrManager.is_running())
                            except Exception as e:
                                logger.debug(f"[SteamDB] Async Byparr probe failed: {e}")
                            finally:
                                def _apply():
                                    self._byparr_probe_running = False
                                    self._byparr_running_cached = running
                                    if hasattr(self, "steamdb_container") and hasattr(self, "steamdb_status_value"):
                                        self._apply_steamdb_visor_running(running)

                                from utils.main_thread import post_to_main_thread
                                post_to_main_thread(_apply)

                        import threading as _threading
                        _threading.Thread(target=_probe_byparr, daemon=True, name="byparr_visor_probe").start()
            except Exception as e:
                logger.debug(f"[SteamDB] Error syncing SteamDB visor status: {e}")

        # ASSella Status
        if hasattr(self, "assella_status_value") and self.assella_status_value:
            tool_status = getattr(self, "_tool_update_status", "checking")
            source_label = {
                "github": "GitHub",
                "r2": "R2",
                "github_raw": "GitHub Raw",
            }.get(getattr(self, "_latest_update_source", ""), "")
            via_suffix = f" (via {source_label})" if source_label else ""
            if tool_status == "update_available":
                self.assella_status_value.setText("Update!")
                self.assella_status_value.setStyleSheet(self._get_status_style("warning"))
                self.assella_status_value.setToolTip(
                    f"New version available: {getattr(self, '_latest_remote_version', '')}{via_suffix}"
                )
            elif tool_status == "up_to_date":
                self.assella_status_value.setText("Latest")
                self.assella_status_value.setStyleSheet(self._get_status_style("success"))
                self.assella_status_value.setToolTip(f"ASSella is up to date (v{app_version}{via_suffix})")
            elif tool_status in ("offline", "error", "cant_check"):
                self.assella_status_value.setText("Can't Check")
                self.assella_status_value.setStyleSheet(self._get_status_style("error"))
                self.assella_status_value.setToolTip(
                    f"Could not check for ASSella updates (update server unreachable)\nCurrent version: v{app_version}"
                )
            else:
                self.assella_status_value.setText("Checking...")
                self.assella_status_value.setStyleSheet(self._get_status_style("neutral"))
                self.assella_status_value.setToolTip("Checking for tool updates...")

        # Library Size Stats
        if hasattr(self, "library_size_value") and self.library_size_value:
            if hasattr(self, "game_manager") and self.game_manager:
                stats = self.game_manager.get_library_stats()
                total_games = stats.get("total_games", 0)
                total_bytes = stats.get("total_size", 0)
                total_gb = total_bytes / 1_073_741_824
                self.library_size_value.setText(f"{total_gb:.1f} GB ({total_games} games)")

        # The strip mirrors the (just refreshed) live values.
        self._sync_shell_status_strip()


    def _apply_steamdb_visor_running(self, is_running: bool) -> None:
        if is_running:
            self.steamdb_status_value.setText("Ready")
            self.steamdb_status_value.setStyleSheet(self._get_status_style("success"))
            self.steamdb_status_value.setToolTip(
                "SteamDB: Cloudflare Turnstile bypass active via Byparr\n"
                "Version history, patch notes & depot enrichment enabled."
            )
        else:
            self.steamdb_status_value.setText("Offline")
            self.steamdb_status_value.setStyleSheet(self._get_status_style("neutral"))
            self.steamdb_status_value.setToolTip(
                "SteamDB: Solver is currently offline.\n"
                "It will start automatically when version history or builds are accessed."
            )

    def check_steamdb_status(self) -> None:
        """Asynchronously verify that SteamDB is accessible via fast-path or Byparr."""
        if getattr(self, "_steamdb_check_running", False):
            return

        try:
            import importlib.util
            from core.steamdb_scraper import ByparrManager

            has_solver_fast = ByparrManager.is_available() or (importlib.util.find_spec("curl_cffi") is not None)
            if not has_solver_fast:
                if hasattr(self, "steamdb_container"):
                    self.steamdb_container.setVisible(False)
                return
        except Exception as e:
            logger.debug(f"[SteamDB] Solver availability check failed: {e}")
            return

        self._steamdb_check_running = True
        if hasattr(self, "steamdb_status_value") and self.steamdb_status_value:
            self.steamdb_status_value.setText("Checking...")
            self.steamdb_status_value.setStyleSheet(self._get_status_style("neutral"))
            self.steamdb_status_value.setToolTip("Verifying SteamDB connection and bypass status...")

        def _worker():
            try:
                from core.steamdb_scraper import ByparrManager, cffi_requests, verify_steamdb_status
                from utils.network_status import is_hard_offline

                has_solver = ByparrManager.is_available() or bool(cffi_requests)
                if is_hard_offline():
                    ok, provider = False, "Offline"
                else:
                    ok, provider = verify_steamdb_status(timeout_seconds=5)
                logger.info(f"[SteamDB Visor] verify_steamdb_status result: {ok} ({provider})")
                self._main_thread_callable.emit(lambda: self._on_steamdb_status_result(ok, provider, has_solver))
            except Exception as e:
                logger.debug(f"[SteamDB] Error during SteamDB status verification: {e}")
                self._main_thread_callable.emit(lambda: self._on_steamdb_status_result(False, "Offline", True))
            finally:
                self._steamdb_check_running = False

        threading.Thread(target=_worker, daemon=True).start()

    def _on_steamdb_status_result(self, is_working: bool, provider: str = "", has_solver: bool = True) -> None:
        """Update the (non-strip) SteamDB value; the Home strip never shows it."""
        self._steamdb_verified = is_working
        if hasattr(self, "steamdb_container") and hasattr(self, "steamdb_status_value"):
            self.steamdb_container.setVisible(False)
            if not has_solver:
                return
            if is_working:
                self.steamdb_status_value.setText("Ready")
                self.steamdb_status_value.setStyleSheet(self._get_status_style("success"))
                mode_info = f" via {provider}" if provider else ""
                self.steamdb_status_value.setToolTip(
                    f"SteamDB: Active{mode_info}\n"
                    "Version history, patch notes & depot enrichment enabled."
                )
                logger.info(f"[SteamDB Visor] SteamDB status updated to: Ready ({provider})")
            else:
                self.steamdb_status_value.setText("Offline")
                self.steamdb_status_value.setStyleSheet(self._get_status_style("neutral"))
                self.steamdb_status_value.setToolTip(
                    "SteamDB: Service or solver is currently offline.\n"
                    "It will start automatically when version history or builds are accessed."
                )
                logger.info("[SteamDB Visor] SteamDB status updated to: Offline")

    def refresh_hubcap_stats(self, force: bool = False) -> None:
        """Fetch user statistics from Hubcap API asynchronously.
        When online, queries are throttled to once every 5 minutes (300s).
        """
        from core.manifest_provider import active_provider_id

        curr_prov_id = active_provider_id()
        if curr_prov_id != getattr(self, "_last_stats_provider_id", None):
            force = True
        self._last_stats_provider_id = curr_prov_id

        now = time.time()
        last_refresh = getattr(self, "_last_hubcap_refresh_time", 0.0)
        current_hubcap = self.hubcap_conn_value.text() if hasattr(self, "hubcap_conn_value") else "Connecting..."
        is_online = current_hubcap.startswith("Online")
        throttle_interval = 300.0 if is_online else 30.0
        if not force and (now - last_refresh < throttle_interval):
            logger.debug(f"[Hubcap] Skipping stats refresh - throttled (called <{int(throttle_interval)}s ago)")
            return
        self._last_hubcap_refresh_time = now

        # Also refresh Steam and SLS status locally
        self.refresh_system_status()

        # Trigger background network checks if offline/connecting or forced
        current_hubcap = self.hubcap_conn_value.text() if hasattr(self, "hubcap_conn_value") else "Connecting..."
        current_steam = self.steam_conn_value.text() if hasattr(self, "steam_conn_value") else "Connecting..."
        if force or current_hubcap in ("Connecting...", "Offline") or current_steam in ("Connecting...", "Offline"):
            self._check_network_connections_async(force=force)

        if not self.stats_task_runner:
            self.stats_task_runner = TaskRunner(self)

        from core.manifest_provider import get_active_provider_label, active_provider_supports, Capability

        prov_short = get_active_provider_label(full=False)
        prov_full = get_active_provider_label(full=True)
        if hasattr(self, "hubcap_conn_lbl") and self.hubcap_conn_lbl:
            self.hubcap_conn_lbl.setText(f"{prov_short}:")

        if not active_provider_supports(Capability.ACCOUNT_STATS):
            if hasattr(self, "hubcap_api_value") and self.hubcap_api_value:
                self.hubcap_api_value.setText("API: N/A")
                self.hubcap_api_value.setStyleSheet(f"color: {self._shell_tokens()[3]['ink_muted']}; font-style: italic;")
                self.hubcap_api_value.setToolTip(f"No API quota tracked for {prov_full}.")
            if hasattr(self, "active_hubcap_label") and self.active_hubcap_label:
                self.active_hubcap_label.setText(f"{prov_short}: Active")
                self.active_hubcap_label.setStyleSheet(f"color: {self._shell_tokens()[3]['ink_muted']};")
            self._sync_shell_status_strip()
            return

        # Set stats text to loading and restore active stylesheet
        _api_ink = self._shell_tokens()[3]["ink"]
        _active_api_style = f"color: {_api_ink}; font-size: 11px; font-weight: bold; background: transparent; border: none;"
        if hasattr(self, "hubcap_api_value") and self.hubcap_api_value:
            self.hubcap_api_value.setStyleSheet(_active_api_style)
            self.hubcap_api_value.setText("API: Loading...")
        if hasattr(self, "active_hubcap_label") and self.active_hubcap_label:
            self.active_hubcap_label.setStyleSheet(f"color: {_api_ink}; font-weight: bold;")
            self.active_hubcap_label.setText(f"{prov_short}: Loading...")
        self._sync_shell_status_strip()

        def get_all_hubcap_stats():
            # Imported on the worker thread: morrenus_api takes ~0.1s to import.
            from core.morrenus_api import get_all_hubcap_stats as _fetch

            return _fetch(force=force)

        worker = self.stats_task_runner.run(get_all_hubcap_stats)
        worker.finished.connect(self._on_user_stats_loaded)
        worker.error.connect(self._on_user_stats_error)

    def _check_network_connections_async(self, force: bool = False) -> None:
        """Run connection check once in background thread."""
        from core.manifest_provider import active_provider_id

        prov_id = active_provider_id(self.settings) if self.settings else "hubcap"

        def run_check():
            try:
                from utils.network_status import run_connection_check
                steam_ok, prov_ok, prov_mode = run_connection_check(force=force, provider_id=prov_id)
            except Exception as e:
                logger.error(f"Error running network connection check: {e}")
                steam_ok, prov_ok, prov_mode = False, False, "Offline"

            # Update values thread-safely via QMetaObject.invokeMethod
            QMetaObject.invokeMethod(
                self,
                "_on_connections_checked",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(bool, steam_ok),
                Q_ARG(bool, prov_ok),
                Q_ARG(str, prov_mode),
            )

        threading.Thread(target=run_check, daemon=True).start()

    @pyqtSlot(bool, bool, str)
    def _on_connections_checked(self, steam_ok: bool, prov_ok: bool, prov_mode: str) -> None:
        """Called thread-safely when background connection check completes."""
        from core.manifest_provider import get_active_provider_label

        prov_short = get_active_provider_label(full=False)
        if hasattr(self, "hubcap_conn_lbl") and self.hubcap_conn_lbl:
            self.hubcap_conn_lbl.setText(f"{prov_short}:")
        if hasattr(self, "hubcap_conn_value") and self.hubcap_conn_value:
            if prov_ok:
                lbl = f"Online ({prov_mode})" if prov_mode and prov_mode not in ("Online", "Direct") else "Online"
                self.hubcap_conn_value.setText(lbl)
                self.hubcap_conn_value.setStyleSheet(self._get_status_style("success"))
            else:
                self.hubcap_conn_value.setText("Offline")
                self.hubcap_conn_value.setStyleSheet(self._get_status_style("error"))

        # If online and tool update check is in checking/offline state, trigger check
        if (steam_ok or prov_ok) and getattr(self, "_tool_update_status", "checking") in ("checking", "offline"):
            if not getattr(self, "_tool_update_check_running", False):
                self.check_tool_updates()

        # The async connection check has completed: refresh the header's
        # live Steam mirror from the actual Steam label. ``steam_ok`` is
        # store reachability, not the client-process label, so the mirror
        # copies the label rather than inventing a value from it. If that
        # label is still a placeholder, run the local probe now so the
        # mirror shows the real process state instead of "Checking...".
        steam_source = getattr(self, "steam_conn_value", None)
        if steam_source is not None and steam_source.text() in ("Checking...", "Connecting...", ""):
            try:
                self.refresh_system_status_now()
            except Exception as e:
                logger.debug(f"[Shell] Steam mirror refresh after connection check skipped: {e}")
        self._sync_shell_status_strip()

    def _on_user_stats_loaded(self, result: dict) -> None:
        """Handle async hubcap stats load success."""
        if not isinstance(result, dict):
            return

        from core.manifest_provider import get_active_provider_label
        prov_short = get_active_provider_label(full=False)
        prov_full = get_active_provider_label(full=True)

        stats = result.get("user_stats", {})
        _gen_usage = result.get("gen_usage", {})

        if not isinstance(stats, dict) or "error" in stats:
            err_msg = stats.get("error", "Unknown error") if isinstance(stats, dict) else "Invalid response"
            logger.warning(f"Failed to load user stats: {err_msg}")
            val = "No Key" if "key is not set" in err_msg.lower() else "Error"
            if hasattr(self, "hubcap_api_value") and self.hubcap_api_value:
                self.hubcap_api_value.setText(val)
            if hasattr(self, "active_hubcap_label") and self.active_hubcap_label:
                self.active_hubcap_label.setText(f"{prov_short}: {val}")
            self._sync_shell_status_strip()
            return

        # 1. Daily usage (Manifests)
        usage = stats.get("daily_usage", 0)
        limit = stats.get("daily_limit", 55)

        # 2. Key Expiry and color-coded status (only when provider exposes expiry data)
        expires_at = stats.get("api_key_expires_at")
        if expires_at is not None or stats.get("is_hubcap_stats", True):
            from core.morrenus_api import compute_api_key_expiry_info

            api_key = self.settings.value("morrenus_api_key", "", type=str) if self.settings else ""
            expiry_info = compute_api_key_expiry_info(
                expires_at,
                api_key=api_key,
                settings=self.settings,
            )

            time_text = expiry_info["text"]
            accent_color = self.settings.value("accent_color", "#C06C84", type=str) if self.settings else "#C06C84"
            from utils.color_utils import get_semantic_colors
            sem_colors = get_semantic_colors(accent_color)
            status_key = expiry_info.get("status", "success")
            color = sem_colors.get(status_key, expiry_info.get("color", "#a8dab5"))

            quota_str = f'API: {usage}/{limit} | <span style="color: {color}; font-weight: bold;">{time_text}</span>'

            if expiry_info["is_lifetime"]:
                exp_desc = "Lifetime key (Never expires)"
            elif expiry_info["is_expired"]:
                exp_desc = f"{expiry_info['formatted_date']} (Expired)"
            elif expiry_info["hours"] <= 24:
                exp_desc = f"{expiry_info['formatted_date']} ({time_text} remaining, {expiry_info['percentage']:.0f}% left)"
            else:
                exp_desc = f"{expiry_info['formatted_date']} ({expiry_info['days']}d remaining, {expiry_info['percentage']:.0f}% left)"
        else:
            quota_str = f"API: {usage}/{limit}"
            exp_desc = "No expiry data"

        tooltip_str = (
            f"{prov_full} API:\n"
            f"• Daily Manifests: {usage} / {limit} (resets at 00:00 UTC)\n"
            f"• API Key Expiry: {exp_desc}"
        )

        _api_ink = self._shell_tokens()[3]["ink"]
        _active_api_style = f"color: {_api_ink}; font-size: 11px; font-weight: bold; background: transparent; border: none;"
        if hasattr(self, "hubcap_api_value") and self.hubcap_api_value:
            self.hubcap_api_value.setStyleSheet(_active_api_style)
            self.hubcap_api_value.setText(quota_str)
            self.hubcap_api_value.setToolTip(tooltip_str)
        if hasattr(self, "active_hubcap_label") and self.active_hubcap_label:
            self.active_hubcap_label.setText(f"{prov_short}: {quota_str}")
            self.active_hubcap_label.setToolTip(tooltip_str)

        # Hubcap is confirmed reachable and functional: ensure visor connection label reflects Online
        if hasattr(self, "hubcap_conn_value") and self.hubcap_conn_value:
            from utils.isp_bypass import connection_status
            mode = connection_status if connection_status in ("Direct", "DoH", "Tor", "Wire", "Stealth", "Proxy") else "Online"
            lbl = f"Online ({mode})" if mode not in ("Online", "Direct") else "Online"
            self.hubcap_conn_value.setText(lbl)
            self.hubcap_conn_value.setStyleSheet(self._get_status_style("success"))

        if getattr(self, "_tool_update_status", "checking") in ("checking", "offline"):
            if not getattr(self, "_tool_update_check_running", False):
                self.check_tool_updates()
        self._sync_shell_status_strip()

    def _on_user_stats_error(self, err_tuple: tuple) -> None:
        """Handle async hubcap stats load error."""
        logger.error(f"Async user stats load failed: {err_tuple[1]}")
        if hasattr(self, "hubcap_api_value") and self.hubcap_api_value:
            self.hubcap_api_value.setText("Error")
        if hasattr(self, "active_hubcap_label") and self.active_hubcap_label:
            self.active_hubcap_label.setText("Hubcap: Error")
        self._sync_shell_status_strip()