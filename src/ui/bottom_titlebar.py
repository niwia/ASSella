import logging
import math
import re
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer, QPropertyAnimation
from PyQt6.QtGui import QColor, QFont, QIcon, QMouseEvent, QPainter, QPen, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
    QGraphicsOpacityEffect,
)

from utils.color_utils import render_svg_pixmap
from utils.helpers import get_base_path, get_data_file_path
from utils.settings import get_settings
from utils.version import app_version
from utils.paths import Paths
from .widgets.starfield import StarField, fleck_color, prefers_reduced_motion
from .assets import (
    BOOK_SVG,
    DISCORD_SVG,
    GEAR_SVG,
    GITHUB_SVG,
    MAXIMIZE,
    MINIMIZE,
    POWER_SVG,
    SEARCH_SVG,
)

logger = logging.getLogger(__name__)


class ClickableLabel(QLabel):
    """A QLabel that emits a callback when clicked."""

    def __init__(
        self,
        text: str,
        parent: Optional[QWidget] = None,
        callback: Optional[Callable[[], None]] = None,
    ):
        super().__init__(text, parent)
        self.callback = callback
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.callback:
            self.callback()
        super().mousePressEvent(event)


class _ShellTabButton(QPushButton):
    """Flat shell tab: no filled/box selection, accent label when checked.

    The checked underline is drawn here (a short soft accent halo under a
    fine 1px core) because QSS has no glow. The focus ring is drawn only for
    keyboard focus (Tab/Backtab): a mouse click (or programmatic/default
    focus) must not box the selected tab, so the ring the user sees after
    clicking is the underline, never a rectangle. The accent is cached by
    :meth:`set_accent` on style refreshes -- painting never reads settings.
    No timers/animation.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._keyboard_focus = False
        self._accent = QColor("#C06C84")

    def set_accent(self, accent) -> None:
        """Cache the theme accent (called from the style pass, not per paint)."""
        color = QColor(accent)
        if color.isValid() and color != self._accent:
            self._accent = color
            self.update()

    def focusInEvent(self, event) -> None:  # noqa: N802 - Qt naming
        # Only Tab/Backtab arrival counts as keyboard focus; mouse,
        # programmatic and window-activation focus stay ring-free.
        self._keyboard_focus = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        )
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._keyboard_focus = False
        super().focusOutEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._keyboard_focus = False
        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        accent = self._accent
        if not accent.isValid():
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = self.rect()
            if self.isChecked():
                # Short underline: just wider than the label, centred, with
                # two faint halo rows under the crisp core line.
                text_half = self.fontMetrics().horizontalAdvance(self.text()) / 2.0
                half = min(
                    max(10.0, text_half + 6.0), max(0.0, (rect.width() - 16) / 2.0)
                )
                centre = rect.center().x()
                x0 = int(round(centre - half))
                x1 = int(round(centre + half))
                width = max(0, x1 - x0)
                y = rect.bottom() - 3
                for offset, alpha in ((2, 22), (1, 55)):
                    glow = QColor(accent)
                    glow.setAlpha(alpha)
                    painter.fillRect(x0 - offset, y + offset, width + offset * 2, 1, glow)
                core = QColor(accent)
                core.setAlpha(235)
                painter.fillRect(x0, y, width, 1, core)
            if self.hasFocus() and getattr(self, "_keyboard_focus", False):
                ring = QColor(accent)
                ring.setAlpha(200)
                painter.setPen(QPen(ring, 1))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 6, 6)
        except Exception as e:
            logger.debug(f"Shell tab underline skipped: {e}")
        finally:
            painter.end()


class BottomTitleBar(QFrame):
    """Custom title bar displayed at the bottom (or top) of the window."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.parent_window = parent
        self.drag_pos = None
        # ~42px: room for 13px tab labels, the glowing underline and the
        # keyboard focus ring without clipping at 800x410.
        self.setFixedHeight(42)
        self.setObjectName("bottomTitleBar")
        self.no_previous_state = True
        # This bar hosts the Home/Health/Library/Settings/Downloads tabs. The
        # main window's shell chrome hides the legacy nav icon buttons
        # (search/book/gear) via set_shell_navigation_hidden(); standalone
        # use keeps the classic icons.
        self._shell_nav_hidden = False
        self._left_widget: Optional[QWidget] = None
        self._right_widget: Optional[QWidget] = None
        self._tabs_widget: Optional[QWidget] = None
        self.shell_tab_group: Optional[QButtonGroup] = None
        self.shell_home_button: Optional[QPushButton] = None
        self.shell_health_button: Optional[QPushButton] = None
        self.shell_library_button: Optional[QPushButton] = None
        self.shell_settings_button: Optional[QPushButton] = None
        self.shell_downloads_button: Optional[QPushButton] = None
        self.shell_tab_buttons = []
        self._titlebar_grid: Optional[QGridLayout] = None
        self._side_column_width = 0
        self._titlebar_search_layout: Optional[bool] = None

        self.navi_label: Optional[QLabel] = None
        self.title_label: Optional[QLabel] = None
        self.search_controller = None
        self.logo_label: Optional[QLabel] = None
        self.version_label: Optional[ClickableLabel] = None
        self.github_button: Optional[QPushButton] = None

        # Buttons
        self.status_button: Optional[QPushButton] = None
        self.search_button: Optional[QPushButton] = None
        self.game_library_button: Optional[QPushButton] = None
        self.settings_button: Optional[QPushButton] = None
        self.minimize_button: Optional[QPushButton] = None
        self.maximize_button: Optional[QPushButton] = None
        self.close_button: Optional[QPushButton] = None

        from ui.theme import TitlebarSnowState
        self._snow_state = TitlebarSnowState(bin_count=48)
        self._snow_timer = QTimer(self)
        self._snow_timer.setInterval(60)  # ~16 FPS — negligible CPU
        self._snow_timer.timeout.connect(self._tick_snow)
        self._last_hover_x: Optional[float] = None
        self.setMouseTracking(True)

        # Starry navigation background: a real night-sky photograph (or a
        # user override, see _load_navigation_sky) painted behind the tabs,
        # with the synthetic flecks kept only as the no-image fallback. The
        # timer runs at ~16 FPS (smooth drift), only while this bar is
        # visible and motion is allowed, and the pan is computed during the
        # normal paint pass from elapsed seconds -- no settings reads and
        # no file IO per frame (the image is loaded once, here at startup).
        self._star_elapsed = 0.0
        self._star_field = StarField(count=30, seed=13)
        self._star_color = fleck_color(False, 130)
        self._star_timer = QTimer(self)
        self._star_timer.setInterval(60)
        self._star_timer.timeout.connect(self._tick_stars)
        self._christmas = False
        self._sky_pixmap, self._sky_is_custom = self._load_navigation_sky()
        # Theme-surface wash over the photo, refreshed by _apply_style():
        # it pulls the (dark) sky toward the canvas the tab ink was already
        # contrast-checked against, in both themes.
        self._sky_overlay = QColor(7, 11, 24, 168)

        self._setup_ui()
        self._apply_style()
        self._update_button_styles()
        self._update_button_colors()
        self._sync_snow_timer()
        self._sync_star_timer()
        # Style the integrated tabs now; the shell chrome re-styles them on
        # every later theme refresh (it runs at the end of _setup_ui too).
        apply_shell = getattr(parent, "_apply_shell_chrome_style", None)
        if callable(apply_shell):
            try:
                apply_shell()
            except Exception as e:
                logger.debug(f"[Shell] Titlebar tab style skipped: {e}")
        logger.debug("CustomTitleBar initialized.")

    def _setup_ui(self) -> None:
        """Setup the layout and widgets.

        One bar: icon/version | Home/Health/Library/Settings/Downloads tabs |
        links + window controls, with the tabs centred on the full bar
        width (equal-width side columns). The opt-in search field gets
        its own column only while enabled, so it never overlaps the
        tabs; see ``_apply_titlebar_layout``.
        """
        grid = QGridLayout(self)
        self._titlebar_grid = grid
        grid.setContentsMargins(8, 0, 8, 0)
        grid.setSpacing(8)

        left_widget = self._create_left_section()
        right_widget = self._create_right_section()
        self._left_widget = left_widget
        self._right_widget = right_widget

        # The title text/logo was removed (see _update_title_logo): keep
        # the widget for visibility-mode callers but pin it to zero size
        # and out of every layout, so it can never paint over (or eat
        # clicks from) the centred tabs sharing its old cell.
        self.title_label = QLabel()
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.title_label.setFixedSize(0, 0)
        self.title_label.move(0, 0)
        self.title_label.lower()

        from ui.top_bar_search import TopBarSearch
        self.search_controller = TopBarSearch(self.parent_window, self)

        tabs_widget = self._create_tabs_widget()
        self._tabs_widget = tabs_widget

        self._refresh_side_column_width()
        self._apply_titlebar_layout(
            bool(get_settings().value("title_bar_search_enabled", False, type=bool))
        )

        self.refresh_search_mode()

    def _refresh_side_column_width(self) -> None:
        """Width both side columns share so the tab column stays centred."""
        widths = [0]
        for widget in (self._left_widget, self._right_widget):
            if widget is None:
                continue
            try:
                # Include each side's pinned minimum so both columns get
                # the same forced width even after the legacy nav icons
                # are hidden (the right section keeps its creation-time
                # minimumSize); equal columns are what centre the tabs.
                widths.append(widget.sizeHint().width())
                widths.append(widget.minimumSizeHint().width())
                widths.append(widget.minimumWidth())
            except Exception:
                logger.debug("Could not measure titlebar side widget", exc_info=True)
        self._side_column_width = max(widths)

    def _apply_titlebar_layout(self, search_visible: bool) -> None:
        """Place left/tabs/right (and, in search mode, the search field).

        Normal mode: equal fixed side columns make the stretched centre
        column's midpoint the bar's midpoint, so the tabs are centred on
        the full titlebar with no overlap against the side sections.
        Search mode: the field takes its own stretched column between
        tabs and controls instead.
        """
        grid = self._titlebar_grid
        if grid is None:
            return
        left_widget = self._left_widget
        right_widget = self._right_widget
        tabs_widget = self._tabs_widget
        search_input = (
            self.search_controller.input if self.search_controller else None
        )
        for widget in (left_widget, tabs_widget, self.title_label, search_input, right_widget):
            if widget is not None:
                grid.removeWidget(widget)
        for col in range(4):
            grid.setColumnStretch(col, 0)
            grid.setColumnMinimumWidth(col, 0)
        if search_visible:
            grid.addWidget(left_widget, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            grid.addWidget(tabs_widget, 0, 1, Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(search_input, 0, 2, Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(right_widget, 0, 3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            grid.setColumnStretch(2, 1)
        else:
            grid.setColumnMinimumWidth(0, self._side_column_width)
            grid.setColumnMinimumWidth(2, self._side_column_width)
            grid.addWidget(left_widget, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            # Empty title label stays out of the grid (zero-size, lowered
            # in _setup_ui/refresh_search_mode) — no centre-cell overlap.
            grid.addWidget(tabs_widget, 0, 1, Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(right_widget, 0, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            grid.setColumnStretch(1, 1)
        self._titlebar_search_layout = bool(search_visible)

    def _create_tabs_widget(self) -> QWidget:
        """The integrated Home/Health/Library/Settings/Downloads tab strip."""
        widget = QWidget(self)
        widget.setObjectName("shell_tabs")
        widget.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        group = QButtonGroup(widget)
        group.setExclusive(True)
        self.shell_tab_group = group

        parent = self.parent_window

        def _tab(text, object_name, handler):
            btn = _ShellTabButton(text, widget)
            btn.setObjectName(object_name)
            btn.setAccessibleName(text)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setAutoDefault(False)
            # Readable ~13px labels (the shell chrome stylesheet paints at
            # the same size); measure the minimum from this font so the
            # full label can never clip, even at 800px wide.
            _font = QFont(btn.font())
            _font.setPixelSize(13)
            btn.setFont(_font)
            btn.setFixedHeight(32)
            # Guarantee the full label fits: never let the tab column
            # squeeze a tab below its text width.
            btn.setMinimumWidth(btn.fontMetrics().horizontalAdvance(text) + 24)
            group.addButton(btn)
            layout.addWidget(btn)
            btn.clicked.connect(lambda _checked=False: handler())
            return btn

        def _open_health():
            fn = getattr(parent, "open_health", None)
            if callable(fn):
                fn()
            else:
                parent.open_settings(initial_tab="Health")

        self.shell_home_button = _tab(
            "Home", "shell_home_tab", lambda: parent.show_home()
        )
        self.shell_health_button = _tab(
            "Health", "shell_health_tab", _open_health
        )
        self.shell_health_button.setToolTip("Show health")
        self.shell_library_button = _tab(
            "Library", "shell_library_tab", lambda: parent.open_game_library()
        )
        self.shell_settings_button = _tab(
            "Settings", "shell_settings_tab", lambda: parent.open_settings()
        )
        self.shell_downloads_button = _tab(
            "Downloads",
            "shell_downloads_tab",
            lambda: parent.toggle_downloads_surface(),
        )
        self.shell_downloads_button.setToolTip("Show downloads")
        self.shell_tab_buttons = [
            self.shell_home_button,
            self.shell_health_button,
            self.shell_library_button,
            self.shell_settings_button,
            self.shell_downloads_button,
        ]
        # The shell chrome on the parent mirrors these button refs.
        if parent is not None:
            parent.shell_home_button = self.shell_home_button
            parent.shell_health_button = self.shell_health_button
            parent.shell_library_button = self.shell_library_button
            parent.shell_settings_button = self.shell_settings_button
            parent.shell_downloads_button = self.shell_downloads_button
            parent.shell_tab_group = group
        return widget

    def _clamp_search_width(self) -> None:
        """Keep the opt-in search field inside the space the tabs leave."""
        controller = getattr(self, "search_controller", None)
        field = getattr(controller, "input", None) if controller else None
        if field is None or not field.isVisible() or self.width() <= 0:
            return
        used = 0
        for widget in (self._left_widget, self._tabs_widget, self._right_widget):
            if widget is not None and widget.isVisible():
                used += max(widget.sizeHint().width(), widget.minimumSizeHint().width())
        available = self.width() - used - 56
        if available >= 140:
            field.setFixedWidth(max(140, min(480, available)))

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        self._clamp_search_width()

    def refresh_search_mode(self) -> None:
        """Toggle between the live top-bar search widget and the classic title + search button."""
        settings = get_settings()
        use_widget = settings.value("title_bar_search_enabled", False, type=bool)

        if self.search_controller and self.search_controller.input:
            self.search_controller.input.setVisible(use_widget)
            if not use_widget:
                self.search_controller.close()

        if self.title_label:
            # Empty since the logo removal: keep the visible flag in step
            # for callers, but pinned at zero size below the tabs so it
            # can never obscure a tab glyph or steal its clicks.
            self.title_label.setFixedSize(0, 0)
            self.title_label.setVisible(not use_widget)
            self.title_label.lower()

        if self.search_button:
            self.search_button.setVisible(not use_widget and not self._shell_nav_hidden)
        if self._shell_nav_hidden:
            if self.game_library_button:
                self.game_library_button.setVisible(False)
            if self.settings_button:
                self.settings_button.setVisible(False)
        # Switching search mode swaps the grid arrangement (centred tabs
        # vs. tabs + own search column); unchanged mode costs nothing.
        if self._titlebar_search_layout is not None and self._titlebar_search_layout != bool(use_widget):
            self._apply_titlebar_layout(bool(use_widget))
        self._clamp_search_width()

    def set_shell_navigation_hidden(self, hidden: bool) -> None:
        """Hide the duplicated nav icons; the tabs in this bar own navigation."""
        self._shell_nav_hidden = bool(hidden)
        if self._shell_nav_hidden:
            for btn in (self.search_button, self.game_library_button, self.settings_button):
                if btn is not None:
                    btn.setVisible(False)
        else:
            self.refresh_search_mode()
            if self.game_library_button:
                self.game_library_button.setVisible(True)
            if self.settings_button:
                self.settings_button.setVisible(True)
        # Hiding/showing the nav icons changes the right section's width;
        # re-measure the shared side column and re-centre the tabs.
        self._refresh_side_column_width()
        _search_on = bool(
            self.search_controller
            and self.search_controller.input
            and self.search_controller.input.isVisible()
        )
        self._apply_titlebar_layout(_search_on)
        self.refresh_search_mode()

    def _create_left_section(self) -> QWidget:
        """Create the left section containing animation and version."""
        widget = QWidget()
        widget.setObjectName("titlebarLeft")
        # Own stylesheet beats any background cascaded from the shell's
        # central widget, so the stars and raised bar stay visible.
        widget.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)

        # Navi GIF removed per user request

        self.logo_label = QLabel()
        logo_path = Paths.resource("logo/icon.svg")
        pixmap = render_svg_pixmap(
            str(logo_path), 20, dpr=max(1.0, self.devicePixelRatioF())
        ) if logo_path and logo_path.exists() else QPixmap()
        if pixmap.isNull():
            for fallback_rel in ("logo/icon.png", "logo/accela.png"):
                fb = Paths.resource(fallback_rel)
                if fb and fb.exists():
                    fb_pix = QPixmap(str(fb))
                    if not fb_pix.isNull():
                        pixmap = fb_pix.scaled(
                            20, 20, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                        )
                        break
        if not pixmap.isNull():
            self.logo_label.setPixmap(pixmap)
        self.logo_label.setStyleSheet("background: transparent;")
        self.logo_label.setToolTip("ASSella")
        layout.addWidget(self.logo_label, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(8)

        accent_color = self._theme_colors()[1]

        self.version_label = ClickableLabel(
            app_version,
            self.parent_window,
            getattr(self.parent_window, "open_credits_dialog", None),
        )
        self.version_label.setStyleSheet(f"color: {accent_color}; background: transparent; border: none;")
        self.version_label.setToolTip("View credits")
        layout.addWidget(self.version_label, alignment=Qt.AlignmentFlag.AlignLeft)

        # Pulse fading effect on the version label when an update is available
        self.opacity_effect = QGraphicsOpacityEffect(self)
        self.opacity_effect.setOpacity(1.0)
        self.version_label.setGraphicsEffect(self.opacity_effect)

        self.fade_animation = QPropertyAnimation(self.opacity_effect, b"opacity")
        self.fade_animation.setDuration(3000) # Super slow 3-second cycle
        self.fade_animation.setKeyValueAt(0, 0.15) # Pulse start (almost invisible)
        self.fade_animation.setKeyValueAt(0.5, 0.75) # Pulse peak (75% opacity)
        self.fade_animation.setKeyValueAt(1, 0.15) # Pulse end
        self.fade_animation.setLoopCount(-1) # Infinite looping

        widget.setMinimumSize(widget.sizeHint())
        widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return widget


    def _create_right_section(self) -> QWidget:
        """Create the right section containing buttons."""
        widget = QWidget()
        widget.setObjectName("titlebarRight")
        widget.setStyleSheet("background: transparent;")
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addStretch()

        parent = self.parent_window

        self.status_button = self._create_colored_circle_button(
            getattr(parent, "open_status_dialog", None),
            "Download Status",
        )
        self.status_button.setVisible(False)

        self.search_button = self._create_svg_button(
            SEARCH_SVG, getattr(parent, "open_fetch_dialog", None), "Download Game"
        )
        layout.addWidget(self.search_button)

        self.game_library_button = self._create_svg_button(
            BOOK_SVG, getattr(parent, "open_game_library", None), "Game Library"
        )
        layout.addWidget(self.game_library_button)

        self.settings_button = self._create_svg_button(
            GEAR_SVG, getattr(parent, "open_settings", None), "Settings"
        )
        layout.addWidget(self.settings_button)

        self.discord_button = self._create_svg_button(
            DISCORD_SVG, self._open_discord, "Hubcap Manifest"
        )
        layout.addWidget(self.discord_button)

        self.github_button = self._create_svg_button(
            GITHUB_SVG, self._open_github_page, "Open ASSella on GitHub"
        )
        self.github_button.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(self.github_button)

        self.minimize_button = self._create_svg_button(
            MINIMIZE, self._minimize_window, "Minimize"
        )
        layout.addWidget(self.minimize_button)

        self.maximize_button = self._create_svg_button(
            MAXIMIZE, self._maximize_window, "Maximize"
        )
        layout.addWidget(self.maximize_button)

        self.close_button = self._create_svg_button(
            POWER_SVG, self._close_window, "Close"
        )
        layout.addWidget(self.close_button)

        widget.setMinimumSize(widget.sizeHint())
        widget.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return widget

    @staticmethod
    def _bar_surface_color(bg_color) -> QColor:
        """A gently raised bar tone (near #1a1c21 on dark, airy on light)."""
        color = QColor(bg_color)
        if not color.isValid():
            color = QColor("#111318")
        try:
            from ui.theme import _mix

            if color.lightness() > 128:
                return _mix(color, QColor(255, 255, 255), 0.45)
            return _mix(color, QColor("#1a1c21"), 0.65)
        except Exception:
            return color

    def _theme_colors(self) -> tuple[str, str]:
        """Live shell background/accent, falling back to persisted settings.

        The main window owns the active theme; reading only ``get_settings``
        here made the bar keep a stale colour when the shell changed theme
        (e.g. ``ui_state._apply_background_color``) without persisting first.
        """
        background = accent = None
        parent = getattr(self, "parent_window", None)
        if parent is not None:
            background = getattr(parent, "background_color", None)
            accent = getattr(parent, "accent_color", None)
        if not background or not accent:
            settings = get_settings()
            if not background:
                background = settings.value("background_color", "#000000")
            if not accent:
                accent = settings.value("accent_color", "#C06C84")
        return str(background), str(accent)

    def _apply_style(self) -> None:
        """Apply style settings from the parent window."""
        bg_color, accent_color = self._theme_colors()

        from utils.color_utils import surface_overlay_rgb

        surface = self._bar_surface_color(bg_color)
        is_light = surface.lightness() > 128
        self._star_color = fleck_color(is_light, 120 if is_light else 140)
        # Wash the sky photo toward this surface colour (cached here, never
        # recomputed per frame): tab/icon ink is contrast-checked against
        # the surface, so blending the dark photo into it keeps that ink
        # AA-readable on both light and dark themes while the photo's
        # detail still shows through.
        sky_wash = QColor(surface)
        sky_wash.setAlpha(212 if is_light else 168)
        self._sky_overlay = sky_wash
        _ov = surface_overlay_rgb(surface.name())
        self.setStyleSheet(
            f"""
            #bottomTitleBar {{
                background-color: {surface.name()};
            }}
            /* Containers must stay transparent: the shell's central-widget
               QSS cascades a background onto every child, which would paint
               opaque rectangles over the stars and the raised bar. */
            QWidget {{
                background: transparent;
            }}
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 8px;
                padding: 1px;
                margin: 0px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.15);
                border: none;
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.22);
                border: none;
            }}
            QPushButton:focus {{
                border: 1px solid {accent_color};
            }}
            QPushButton:disabled {{
                background-color: transparent;
                border: none;
            }}
            QToolTip {{
                color: {accent_color};
                background-color: {bg_color};
                border: 1px solid {accent_color};
                padding: 2px;
            }}
        """
        )
        if self.title_label:
            self._update_title_logo()

    def update_style(self) -> None:
        """Update the style when colors change."""
        self._apply_style()
        self._update_button_colors()
        self._update_button_styles()
        if self.title_label:
            self._update_title_logo()
        if self.search_controller:
            self.search_controller._apply_style()
        self.refresh_search_mode()
        self._sync_snow_timer()
        self._sync_star_timer()
        # Theme refresh also flows through here; let the shell chrome
        # restyle itself (cached, so unchanged colours cost nothing).
        if self._shell_nav_hidden and self.parent_window is not None:
            apply_shell = getattr(self.parent_window, "_apply_shell_chrome_style", None)
            if callable(apply_shell):
                try:
                    apply_shell()
                except Exception as e:
                    logger.debug(f"Shell chrome style refresh skipped: {e}")

    def _sync_snow_timer(self) -> None:
        # Cached for paintEvent: a holiday check must never run per frame.
        self._christmas = (
            get_settings().value("material_preset", "ocean", type=str) == "christmas"
        )
        if self._christmas and not self._snow_timer.isActive():
            self._snow_timer.start()
        elif not self._christmas and self._snow_timer.isActive():
            self._snow_timer.stop()

    def _tick_snow(self) -> None:
        if not self.isVisible() or self.window().isMinimized():
            return
        self._snow_state.step(0.06, float(self.width()), float(self.height()))
        self.update()

    def _sync_star_timer(self) -> None:
        """Run the slow twinkle only while visible and motion is allowed."""
        if prefers_reduced_motion() or not self.isVisible():
            if self._star_timer.isActive():
                self._star_timer.stop()
            return
        if not self._star_timer.isActive():
            self._star_timer.start()

    def _tick_stars(self) -> None:
        if not self.isVisible():
            # Self-heal if a parent hid us without a hide event: never let
            # the animation timer outlive visibility.
            self._star_timer.stop()
            return
        if self.window().isMinimized():
            return
        # Elapsed seconds, not a wrapped phase: drift wraps per star on the
        # region span, so layers at different speeds never jump.
        self._star_elapsed += self._star_timer.interval() / 1000.0
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self._sync_star_timer()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._star_timer.isActive():
            self._star_timer.stop()
        super().hideEvent(event)

    def add_snow_at(self, x_norm: float, amount: float = 0.35) -> None:
        self._snow_state.accumulate_at(x_norm, amount)

    def shake_snow(self, dx: float, dy: float) -> None:
        self._snow_state.shake(dx, dy)

    def _update_title_logo(self) -> None:
        """Render the custom SVG title logo tinted with the active accent color."""
        if not self.title_label:
            return
        # Center title logo temporarily removed per user request; space kept empty
        self.title_label.setPixmap(QPixmap())
        self.title_label.setText("")
        self.title_label.setToolTip("")

    def _load_navigation_sky(self):
        """Load the navigation background once (called from ``__init__``).

        A user image at ``get_data_file_path('navigation-background.jpg')``
        wins when it exists and decodes -- QPixmap sniffs the content, so
        PNG bytes in that .jpg-named file load fine. Anything missing or
        unreadable falls back to the bundled ``res/night-sky.jpg`` (via
        :meth:`Paths.resource`), and then to an empty pixmap (the
        synthetic flecks take over in paintEvent). Returns
        ``(pixmap, is_custom)``; painting never touches the filesystem.
        """
        candidates = []
        try:
            candidates.append((Path(get_data_file_path("navigation-background.jpg")), True))
        except Exception as e:
            logger.debug(f"Navigation background override lookup skipped: {e}")
        try:
            candidates.append((Paths.resource("night-sky.jpg"), False))
        except Exception as e:
            logger.debug(f"Bundled navigation sky lookup skipped: {e}")
        for path, is_custom in candidates:
            try:
                if not path.exists():
                    continue
                pixmap = QPixmap(str(path))
            except Exception as e:
                logger.debug(f"Navigation background load skipped for {path}: {e}")
                continue
            if not pixmap.isNull():
                return pixmap, is_custom
            logger.debug(f"Navigation background unreadable, falling back: {path}")
        return QPixmap(), False

    def _sky_source_rect(self, pixmap, rect: QRectF) -> QRectF:
        """Cover-crop rect of the sky for ``rect``, with a slow subtle pan.

        The crop keeps the bar's aspect (no stretching); the free axis
        (width for wide bars, height for tall images) drifts sinusoidally
        with the same elapsed clock the flecks used, so reduced-motion
        (timer stopped, elapsed frozen) holds a still sky.
        """
        src_w = float(pixmap.width())
        src_h = float(pixmap.height())
        if src_w <= 0 or src_h <= 0 or rect.width() <= 0 or rect.height() <= 0:
            return QRectF(pixmap.rect())
        aspect = float(rect.width()) / float(rect.height())
        if src_w / src_h > aspect:
            crop_w, crop_h = src_h * aspect, src_h
            slack_x, slack_y = src_w - crop_w, 0.0
        else:
            crop_w, crop_h = src_w, src_w / aspect
            slack_x, slack_y = 0.0, src_h - crop_h
        pan = math.sin(float(getattr(self, "_star_elapsed", 0.0)) * 0.25)
        x = slack_x / 2.0 + pan * slack_x * 0.4
        y = slack_y / 2.0 + pan * slack_y * 0.4
        x = min(max(0.0, x), slack_x)
        y = min(max(0.0, y), slack_y)
        return QRectF(x, y, crop_w, crop_h)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        try:
            # The real night-sky photo sits behind everything (no synthetic
            # grey flecks over it -- bundled or custom); the flecks remain
            # only as the fallback when no image could be loaded. The
            # holiday snow (when enabled) paints over either, as before.
            sky = getattr(self, "_sky_pixmap", None)
            if sky is not None and not sky.isNull() and self.width() > 0 and self.height() > 0:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                rect = QRectF(self.rect())
                painter.drawPixmap(rect, sky, self._sky_source_rect(sky, rect))
                overlay = getattr(self, "_sky_overlay", None)
                if overlay is not None and overlay.isValid() and overlay.alpha() > 0:
                    painter.fillRect(rect, overlay)
            else:
                self._star_field.draw(
                    painter,
                    float(self.width()),
                    float(self.height()),
                    color=self._star_color,
                    elapsed=self._star_elapsed,
                )
            if self._christmas:
                from ui.theme import draw_christmas_titlebar
                occupied = []
                lw = getattr(self, "_left_widget", None)
                if lw and lw.isVisible():
                    occupied.append((0.0, float(lw.geometry().right() + 6)))
                tw = getattr(self, "_tabs_widget", None)
                if tw and tw.isVisible():
                    occupied.append((float(tw.geometry().left() - 6), float(tw.geometry().right() + 6)))
                sc = getattr(self, "search_controller", None)
                if sc and getattr(sc, "input", None) and sc.input.isVisible():
                    sr = sc.input.geometry()
                    occupied.append((float(sr.left() - 6), float(sr.right() + 6)))
                rw = getattr(self, "_right_widget", None)
                if rw and rw.isVisible():
                    occupied.append((float(rw.geometry().left() - 6), float(self.width())))
                draw_christmas_titlebar(
                    painter,
                    self.width(),
                    self.height(),
                    occupied_ranges=occupied,
                    state=self._snow_state,
                )
        except Exception as e:
            logger.debug(f"Titlebar sky overlay skipped: {e}")
        finally:
            painter.end()

    def _update_button_styles(self) -> None:
        """Update all button styles with custom border and background."""
        bg_color = QColor(self._theme_colors()[0])

        bg_hover = bg_color
        hover_lightness = 150
        if bg_color == QColor("#000000"):
            bg_hover = QColor("#282828")
            hover_lightness = 120

        from utils.color_utils import surface_overlay_rgb

        _ov = surface_overlay_rgb(bg_color.name())
        button_style = f"""
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 8px;
                padding: 1px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.15);
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.22);
            }}
            QPushButton:focus {{
                border: 1px solid {bg_hover.lighter(hover_lightness).name()};
            }}
            QPushButton:disabled {{
                background-color: transparent;
                border: none;
            }}
        """

        buttons = [
            self.github_button,
            self.search_button,
            self.minimize_button,
            self.maximize_button,
            self.game_library_button,
            self.settings_button,
            self.discord_button,
            self.close_button,
        ]

        for button in buttons:
            if button:
                button.setStyleSheet(button_style)

    def _update_button_colors(self) -> None:
        """Update all SVG button colors to match the current accent color."""
        accent_color = self._theme_colors()[1]

        buttons = [
            (self.github_button, GITHUB_SVG),
            (self.search_button, SEARCH_SVG),
            (self.minimize_button, MINIMIZE),
            (self.maximize_button, MAXIMIZE),
            (self.game_library_button, BOOK_SVG),
            (self.settings_button, GEAR_SVG),
            (self.discord_button, DISCORD_SVG),
            (self.close_button, POWER_SVG),
        ]

        for button, svg_data in buttons:
            if button:
                self._update_svg_button_color(button, svg_data, accent_color)

        if self.no_previous_state and self.status_button:
            self._update_colored_circle_button(self.status_button, accent_color)

        if self.version_label:
            self.version_label.setStyleSheet(f"color: {accent_color}; background: transparent; border: none;")

        # Cache the accent on each tab: their paint pass must not read settings.
        for tab in getattr(self, "shell_tab_buttons", ()) or ():
            set_accent = getattr(tab, "set_accent", None)
            if callable(set_accent):
                set_accent(accent_color)

    @staticmethod
    def _update_colored_circle_button(button: QPushButton, color: str) -> None:
        """Update a colored circle button's color."""
        try:
            stylesheet = f"""
            QPushButton {{
                border-radius: 10px;
                background-color: {color};
                border: none;
            }}
            QPushButton:hover {{
                border: 2px solid {color};
                background-color: {color};
                opacity: 0.8;
            }}
            QPushButton:pressed {{
                opacity: 0.6;
            }}
            """
            button.setStyleSheet(stylesheet)
        except Exception as e:
            logger.error(f"Failed to update colored circle button: {e}", exc_info=True)

    def update_colored_circle_button(self, button: QPushButton, color: str) -> None:
        self._update_colored_circle_button(button, color)

    @staticmethod
    def _build_svg_pixmap(svg_data: str, color: QColor) -> QPixmap:
        renderer = QSvgRenderer(svg_data.encode("utf-8"))
        icon_size = QSize(16, 16)

        pixmap = QPixmap(icon_size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)

        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter)

        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        painter.fillRect(pixmap.rect(), color)
        painter.end()

        return pixmap

    def _update_svg_button_color(
        self, button: QPushButton, svg_data: str, color: str
    ) -> None:
        """Update a single SVG button's color."""
        try:
            pixmap = self._build_svg_pixmap(svg_data, QColor(color))
            button.setIcon(QIcon(pixmap))

        except Exception as e:
            logger.error(f"Failed to update SVG button color: {e}", exc_info=True)

    def _create_svg_button(
        self,
        svg_data: str,
        on_click: Optional[Callable[[], None]],
        tooltip: str,
    ) -> QPushButton:
        """Create a button with an SVG icon."""
        try:
            button = QPushButton()
            button.setToolTip(tooltip)

            settings = get_settings()
            accent_color = QColor(settings.value("accent_color", "#C06C84"))

            pixmap = self._build_svg_pixmap(svg_data, accent_color)
            button.setIcon(QIcon(pixmap))
            button.setIconSize(pixmap.size())
            button.setFixedSize(20, 20)
            button.setStyleSheet("background-color: transparent; border: none; padding: 1px; margin: 0px;")

            if on_click:
                button.clicked.connect(on_click)
            return button

        except Exception as e:
            logger.error(f"Failed to create SVG button: {e}", exc_info=True)
            fallback_button = QPushButton("X")
            fallback_button.setFixedSize(20, 20)
            if on_click:
                fallback_button.clicked.connect(on_click)
            return fallback_button

    @staticmethod
    def _create_colored_circle_button(
        callback: Optional[Callable[[], None]],
        tooltip_text: str,
    ) -> QPushButton:
        """Create a simple colored circle button."""
        button = QPushButton()
        button.setFixedSize(20, 20)

        if tooltip_text:
            button.setToolTip(tooltip_text)

        if callback:
            button.clicked.connect(callback)

        return button

    def _minimize_window(self) -> None:
        """Minimize the window."""
        self.parent_window.showMinimized()

    def _maximize_window(self) -> None:
        """Maximize or restore the window."""
        if self.parent_window.isMaximized():
            self.parent_window.showNormal()
        else:
            self.parent_window.showMaximized()

    def _close_window(self) -> None:
        """Close the window."""
        self.parent_window.close()

    @staticmethod
    def _open_url(url: str) -> None:
        """Open an external URL in the default browser."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(url))

    def _open_discord(self) -> None:
        """Open the Hubcaps Manifest Discord server."""
        self._open_url("https://discord.gg/hubcapsmanifest")

    def _open_github_page(self) -> None:
        """Open the ASSella GitHub repository."""
        self._open_url("https://github.com/niwia/ASSella")

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Handle mouse press for window movement."""
        if event.button() != Qt.MouseButton.LeftButton:
            event.accept()
            return

        # Check if we're not on a resize handle (border area)
        border_width = 6
        pos = event.pos()
        width = self.width()
        height = self.height()

        on_left_border = pos.x() <= border_width
        on_right_border = pos.x() >= width - border_width
        on_top_border = pos.y() <= border_width
        on_bottom_border = pos.y() >= height - border_width

        if on_left_border or on_right_border or on_top_border or on_bottom_border:
            event.accept()
            return

        window = self.window().windowHandle()
        if window is not None:
            window.startSystemMove()

        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        """Gentle snow-shake impulse when sweeping across the titlebar (helpful on Wayland)."""
        if self._snow_timer.isActive():
            x = float(event.position().x())
            if self._last_hover_x is not None:
                dx = x - self._last_hover_x
                if abs(dx) >= 12.0:
                    self._snow_state.shake(dx * 0.45, 0.0)
            self._last_hover_x = x
        super().mouseMoveEvent(event)

    def show_update_indicator(self, show: bool) -> None:
        """Blink the version label when an update is available."""
        if hasattr(self, "version_label") and self.version_label:
            if show:
                self.version_label.setToolTip("Update available — click to view & install")
                self.fade_animation.start()
            else:
                self.fade_animation.stop()
                if hasattr(self, "opacity_effect") and self.opacity_effect:
                    self.opacity_effect.setOpacity(1.0)
                self.version_label.setToolTip("View credits")

    def trigger_update_flow(self) -> None:
        """Triggers the self-update logic on the main window."""
        if hasattr(self, "parent_window") and self.parent_window:
            if hasattr(self.parent_window, "run_self_update"):
                self.parent_window.run_self_update()


"""
The wired might actually be thought of as a highly advanced upper layer of
the real world. In other words, physical reality is nothing but an illusion,
a hologram of the information that flows to us through the wired.
This is because the body, physical motion, the activity of the human brain
is merely a physical phenomenon, simply caused by synapses delivering
electrical impulses.
The physical body exists at a less evolved plane only to verify one's
existence in the universe.
"""
