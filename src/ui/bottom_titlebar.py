import logging
import re
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer, QPropertyAnimation
from PyQt6.QtGui import QColor, QIcon, QMouseEvent, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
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
from utils.helpers import get_base_path
from utils.settings import get_settings
from utils.version import app_version
from utils.paths import Paths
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


class BottomTitleBar(QFrame):
    """Custom title bar displayed at the bottom (or top) of the window."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.parent_window = parent
        self.drag_pos = None
        self.setFixedHeight(32)
        self.no_previous_state = True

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

        self._setup_ui()
        self._apply_style()
        self._update_button_styles()
        self._update_button_colors()
        self._sync_snow_timer()
        logger.debug("CustomTitleBar initialized.")

    def _setup_ui(self) -> None:
        """Setup the layout and widgets."""
        # Use QGridLayout so the search field sits at the true geometric centre
        # regardless of how wide the left / right sections are.
        grid = QGridLayout(self)
        grid.setContentsMargins(5, 0, 5, 0)
        grid.setSpacing(5)

        left_widget = self._create_left_section()
        right_widget = self._create_right_section()
        self._left_widget = left_widget
        self._right_widget = right_widget

        self.title_label = QLabel()
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )

        from ui.top_bar_search import TopBarSearch
        self.search_controller = TopBarSearch(self.parent_window, self)

        # col 0: left  (stretch=1) | col 1: title/search (stretch=2) | col 2: right (stretch=1)
        grid.addWidget(left_widget, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self.title_label, 0, 1, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(self.search_controller.input, 0, 1, Qt.AlignmentFlag.AlignCenter)
        grid.addWidget(right_widget, 0, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(2, 1)

        self.refresh_search_mode()

    def refresh_search_mode(self) -> None:
        """Toggle between the live top-bar search widget and the classic title + search button."""
        settings = get_settings()
        use_widget = settings.value("title_bar_search_enabled", False, type=bool)

        if self.search_controller and self.search_controller.input:
            self.search_controller.input.setVisible(use_widget)
            if not use_widget:
                self.search_controller.close()

        if self.title_label:
            self.title_label.setVisible(not use_widget)

        if self.search_button:
            self.search_button.setVisible(not use_widget)

    def _create_left_section(self) -> QWidget:
        """Create the left section containing animation and version."""
        widget = QWidget()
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
        self.logo_label.setToolTip("ASSella")
        layout.addWidget(self.logo_label, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(6)

        settings = get_settings()
        accent_color = settings.value("accent_color", "#C06C84")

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
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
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

    def _apply_style(self) -> None:
        """Apply style settings from the parent window."""
        settings = get_settings()
        bg_color = settings.value("background_color", "#000000")
        accent_color = settings.value("accent_color", "#C06C84")

        self.setStyleSheet(
            f"""
            QFrame {{
                background-color: {bg_color};
            }}
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 3px;
                padding: 1px;
                margin: 0px;
                min-width: 20px;
                max-width: 20px;
                min-height: 20px;
                max-height: 20px;
            }}
            QPushButton:hover {{
                background-color: rgba(255, 255, 255, 0.15);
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

    def _sync_snow_timer(self) -> None:
        is_xmas = get_settings().value("material_preset", "ocean", type=str) == "christmas"
        if is_xmas and not self._snow_timer.isActive():
            self._snow_timer.start()
        elif not is_xmas and self._snow_timer.isActive():
            self._snow_timer.stop()

    def _tick_snow(self) -> None:
        if not self.isVisible() or self.window().isMinimized():
            return
        self._snow_state.step(0.06, float(self.width()), float(self.height()))
        self.update()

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

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        try:
            settings = get_settings()
            if settings.value("material_preset", "ocean", type=str) == "christmas":
                painter = QPainter(self)
                from ui.theme import draw_christmas_titlebar
                occupied = []
                lw = getattr(self, "_left_widget", None)
                if lw and lw.isVisible():
                    occupied.append((0.0, float(lw.geometry().right() + 6)))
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
            logger.debug(f"Titlebar holiday snow overlay skipped: {e}")

    def _update_button_styles(self) -> None:
        """Update all button styles with custom border and background."""
        settings = get_settings()
        bg_color = QColor(settings.value("background_color", "#000000"))

        bg_hover = bg_color
        hover_lightness = 150
        if bg_color == QColor("#000000"):
            bg_hover = QColor("#282828")
            hover_lightness = 120

        button_style = f"""
            QPushButton {{
                background-color: transparent;
                border: none;
                border-radius: 3px;
                padding: 1px;
            }}
            QPushButton:hover {{
                background-color: {bg_hover.lighter(hover_lightness).name()};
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
        settings = get_settings()
        accent_color = settings.value("accent_color", "#C06C84")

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
