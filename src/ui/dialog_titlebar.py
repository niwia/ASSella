import logging
from typing import Optional, Union
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor, QIcon, QMouseEvent, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from ui.assets import CLOSE, MAXIMIZE, MINIMIZE
from ui.theme import _mix, _readable_on
from utils.color_utils import get_best_foreground_color
from utils.settings import get_settings

logger = logging.getLogger(__name__)


class DialogTitleBar(QFrame):
    """Universal in-app title bar matching the main window aesthetic with SVG controls."""

    def __init__(
        self,
        parent_dialog: QWidget,
        title: str = "",
        can_minimize: bool = True,
        can_maximize: bool = True,
        use_power_close: bool = True,
    ):
        super().__init__(parent_dialog)
        self.parent_dialog = parent_dialog
        self.can_minimize = can_minimize
        self.can_maximize = can_maximize
        self.use_power_close = use_power_close
        self.setFixedHeight(32)

        self.title_label = QLabel(title)
        self.minimize_btn: Optional[QPushButton] = None
        self.maximize_btn: Optional[QPushButton] = None
        self.close_btn: Optional[QPushButton] = None
        # Cached by update_style() so paintEvent never reads settings.
        self._is_christmas = False
        self._titlebar_bg = QColor("#111318")
        self._ink = QColor("#f7f8fa")
        self._focus_color = QColor("#a1c9fd")

        self._setup_ui()
        self.update_style()

    def _setup_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 8, 0)
        layout.setSpacing(6)

        # Title Label
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title_label.setStyleSheet("font-weight: bold; font-size: 9.5pt; border: none; background: transparent;")
        layout.addWidget(self.title_label)

        layout.addStretch()

        # Window Action Controls
        if self.can_minimize:
            self.minimize_btn = self._create_svg_button(MINIMIZE, self._on_minimize, "Minimize")
            layout.addWidget(self.minimize_btn)

        if self.can_maximize:
            self.maximize_btn = self._create_svg_button(MAXIMIZE, self._toggle_maximize, "Maximize")
            # Flat + non-default so it cannot take the raised :default button
            # look (or Enter) from the dialog; focus stays keyboard-reachable.
            self.maximize_btn.setFlat(True)
            layout.addWidget(self.maximize_btn)

        # Child dialogs always close with an X (the main window keeps its
        # power button in BottomTitleBar); use_power_close is kept only so
        # existing callers passing it keep working.
        self.close_btn = self._create_svg_button(
            CLOSE, self._on_close, "Close"
        )
        layout.addWidget(self.close_btn)

    def _build_svg_pixmap(self, svg_data: str, color: QColor) -> QPixmap:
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

    def _create_svg_button(self, svg_data: str, on_click, tooltip: str) -> QPushButton:
        btn = QPushButton()
        btn.setToolTip(tooltip)
        btn.setFixedSize(22, 22)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # Keyboard-focusable and never the dialog's default button (Enter
        # must not trigger a window control).
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setAutoDefault(False)
        # Show the glyph from creation; update_style()/update_accent_color()
        # later rebuild the same pixmap in the themed ink.
        pixmap = self._build_svg_pixmap(svg_data, self._ink)
        btn.setIcon(QIcon(pixmap))
        btn.setIconSize(pixmap.size())
        btn.setStyleSheet("background-color: transparent; border: 1px solid transparent; border-radius: 6px; padding: 2px; margin: 0px;")
        if on_click:
            btn.clicked.connect(on_click)
        return btn

    def _apply_button_style(self, btn: QPushButton) -> None:
        ink, focus = self._ink, self._focus_color
        btn.setStyleSheet(
            f"""
            QPushButton {{
                background-color: transparent;
                border: 1px solid transparent;
                border-radius: 6px;
                padding: 2px;
                margin: 0px;
            }}
            QPushButton:hover {{
                background-color: rgba({ink.red()}, {ink.green()}, {ink.blue()}, 0.10);
            }}
            QPushButton:pressed {{
                background-color: rgba({ink.red()}, {ink.green()}, {ink.blue()}, 0.16);
            }}
            QPushButton:focus {{
                background-color: rgba({focus.red()}, {focus.green()}, {focus.blue()}, 0.22);
            }}
            QPushButton:disabled {{
                background-color: transparent;
                border: 1px solid transparent;
            }}
            """
        )

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        try:
            # Cached by update_style() (theme changes call it); no settings
            # reads on the paint path.
            if self._is_christmas:
                painter = QPainter(self)
                from ui.theme import draw_christmas_titlebar
                occupied = []
                if self.title_label and self.title_label.isVisible() and self.title_label.text():
                    tr = self.title_label.geometry()
                    occupied.append((0.0, float(tr.right() + 8)))
                btns = [b for b in (self.minimize_btn, self.maximize_btn, self.close_btn) if b and b.isVisible()]
                if btns:
                    leftmost = min(b.geometry().left() for b in btns)
                    occupied.append((float(leftmost - 6), float(self.width())))
                draw_christmas_titlebar(
                    painter, self.width(), self.height(), occupied_ranges=occupied
                )
        except Exception as e:
            logger.debug(f"Dialog titlebar holiday snow overlay skipped: {e}")

    def update_style(self) -> None:
        """Update colors and icons to match active theme settings.

        Balanced treatment: the bar sits one raised step above the window
        background, the title keeps the accent (contrast-adjusted against
        that raised surface, so a hostile custom accent is darkened/lightened
        rather than used raw), and the window-control icons go neutral ink --
        the accent is reserved for hover/focus affordances.
        """
        settings = get_settings()
        accent = settings.value("accent_color", "#a1c9fd")
        bg = settings.value("background_color", "#111318")
        accent_color = QColor(accent)
        bg_color = QColor(bg)
        if not bg_color.isValid():
            bg_color = QColor("#111318")

        from ui.theme import is_christmas_theme

        self._is_christmas = is_christmas_theme(settings, accent_color)

        ink = QColor(
            get_best_foreground_color(
                bg_color.name(), dark_color="#171a21", light_color="#f7f8fa"
            )
        )
        self._ink = ink
        # Subtle elevated background for the titlebar (raised toward the ink).
        titlebar_bg_color = _mix(bg_color, ink, 0.06)
        self._titlebar_bg = titlebar_bg_color
        readable_accent = _readable_on(accent_color, titlebar_bg_color, 4.5)
        self._focus_color = readable_accent

        self.setStyleSheet(
            f"""
            DialogTitleBar {{
                background-color: {titlebar_bg_color.name()};
                border-bottom: 1px solid rgba({ink.red()}, {ink.green()}, {ink.blue()}, 0.14);
                border-top-left-radius: 12px;
                border-top-right-radius: 12px;
            }}
            """
        )
        self.title_label.setStyleSheet(f"color: {readable_accent.name()}; font-weight: bold; font-size: 9.5pt; border: none; background: transparent;")

        # Update button icons in neutral ink, with hover/focus affordances.
        for btn, svg in [
            (self.minimize_btn, MINIMIZE),
            (self.maximize_btn, MAXIMIZE),
            (self.close_btn, CLOSE),
        ]:
            if btn:
                pixmap = self._build_svg_pixmap(svg, ink)
                btn.setIcon(QIcon(pixmap))
                btn.setIconSize(pixmap.size())
                self._apply_button_style(btn)

    def update_accent_color(self, color: Union[QColor, str]) -> None:
        """Update title text color to the given color (contrast-adjusted).

        The title keeps the caller's colour whenever it already reads at
        4.5:1 against the bar; otherwise the nearest readable shade is used.
        Control icons stay neutral ink and the colour drives focus borders.
        """
        if not color:
            return
        accent_color = QColor(color) if isinstance(color, str) else color
        if not accent_color.isValid():
            return
        readable = _readable_on(accent_color, self._titlebar_bg, 4.5)
        self._focus_color = readable
        self.title_label.setStyleSheet(
            f"color: {readable.name()}; font-weight: bold; font-size: 9.5pt; border: none; background: transparent;"
        )
        for btn, svg in [
            (self.minimize_btn, MINIMIZE),
            (self.maximize_btn, MAXIMIZE),
            (self.close_btn, CLOSE),
        ]:
            if btn:
                pixmap = self._build_svg_pixmap(svg, self._ink)
                btn.setIcon(QIcon(pixmap))
                btn.setIconSize(pixmap.size())
                self._apply_button_style(btn)

    def _on_minimize(self) -> None:
        self.parent_dialog.showMinimized()

    def _toggle_maximize(self) -> None:
        if self.parent_dialog.isMaximized():
            self.parent_dialog.showNormal()
        else:
            self.parent_dialog.showMaximized()

    def _on_close(self) -> None:
        self.parent_dialog.close()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_pos = event.globalPosition().toPoint() - self.parent_dialog.frameGeometry().topLeft()
            window = self.window().windowHandle()
            if window is not None:
                window.startSystemMove()
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if event.buttons() == Qt.MouseButton.LeftButton and hasattr(self, "_drag_start_pos"):
            self.parent_dialog.move(event.globalPosition().toPoint() - self._drag_start_pos)
            event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.can_maximize:
            self._toggle_maximize()
            event.accept()
