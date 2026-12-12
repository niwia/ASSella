"""
Custom animated switch toggle widget for ASSella.
Provides a modern sideways toggle button with smooth animation and high contrast.
"""

from PyQt6.QtCore import Qt, pyqtProperty, pyqtSignal, QPropertyAnimation, QEasingCurve, QRectF
from PyQt6.QtGui import QPainter, QColor, QBrush, QPen, QPainterPath, QPalette
from PyQt6.QtWidgets import QWidget

from ui.theme import _mix
from utils.color_utils import get_best_foreground_color, get_contrast_ratio


class SwitchToggle(QWidget):
    """
    Modern sideways animated switch toggle widget.
    Smoothly slides knob between off and on states with cubic easing.
    """
    toggled = pyqtSignal(bool)

    def __init__(
        self,
        checked: bool = False,
        read_only: bool = False,
        active_color: str = "#4CAF50",
        inactive_color: str = "#374151",
        width: int = 42,
        height: int = 22,
        parent=None,
    ):
        super().__init__(parent)
        self._checked = bool(checked)
        self._read_only = bool(read_only)
        self._active_color = QColor(active_color)
        self._inactive_color = QColor(inactive_color)
        self._hovered = False

        self._w = width
        self._h = height
        self.setFixedSize(self._w, self._h)
        # Keyboard-operable (Space/Enter in keyPressEvent already existed but
        # the widget could never receive focus to use it).
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor if not self._read_only else Qt.CursorShape.ArrowCursor)

        self._knob_diameter = float(self._h - 6)
        self._min_x = 3.0
        self._max_x = float(self._w - self._knob_diameter - 3.0)

        self._circle_pos = self._max_x if self._checked else self._min_x
        self._anim = QPropertyAnimation(self, b"circle_pos", self)
        self._anim.setDuration(130)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)

    @pyqtProperty(float)
    def circle_pos(self) -> float:
        return self._circle_pos

    @circle_pos.setter
    def circle_pos(self, pos: float) -> None:
        self._circle_pos = pos
        self.update()

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool, animate: bool = True) -> None:
        checked = bool(checked)
        if self._checked != checked:
            self._checked = checked
            target = self._max_x if checked else self._min_x
            if animate:
                self._anim.stop()
                self._anim.setStartValue(self._circle_pos)
                self._anim.setEndValue(target)
                self._anim.start()
            else:
                self._circle_pos = target
                self.update()
            self.toggled.emit(self._checked)

    def setReadOnly(self, read_only: bool) -> None:
        self._read_only = bool(read_only)
        self.setCursor(Qt.CursorShape.PointingHandCursor if not self._read_only else Qt.CursorShape.ArrowCursor)
        self.update()

    def isReadOnly(self) -> bool:
        return self._read_only

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not self._read_only:
            self.setChecked(not self._checked)
            event.accept()
        else:
            super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if (
            not self._read_only
            and self.isEnabled()
            and event.key()
            in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Select)
        ):
            self.setChecked(not self._checked)
            event.accept()
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event):
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self.update()
        super().focusOutEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w = self.width()
        h = self.height()

        try:
            from ui.theme import is_christmas_theme
            is_christmas = is_christmas_theme()
        except Exception:
            is_christmas = False

        if is_christmas:
            from ui.theme import paint_christmas_pill_toggle

            paint_christmas_pill_toggle(
                p, w, h, self._checked, float(self._circle_pos), float(self._knob_diameter)
            )
            if self.hasFocus():
                ring = QPainterPath()
                ring.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), h / 2.0, h / 2.0)
                p.setPen(QPen(self.palette().color(QPalette.ColorRole.Highlight), 2.0))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawPath(ring)
            p.end()
            return

        radius = h / 2.0

        # Neutral ink pole from the actual palette surface (no settings
        # reads): near-white on dark windows, near-black on light ones, so
        # hover/border tints stay visible on either polarity.
        pal = self.palette()
        window = pal.color(QPalette.ColorRole.Window)
        ink = pal.color(QPalette.ColorRole.Text)
        if not window.isValid() or get_contrast_ratio(ink.name(), window.name()) < 4.5:
            ink = QColor(
                get_best_foreground_color(
                    window.name() if window.isValid() else "#111318",
                    dark_color="#171a21",
                    light_color="#f7f8fa",
                )
            )

        # Background track color
        track_color = QColor(self._active_color if self._checked else self._inactive_color)
        if self._hovered and self.isEnabled() and not self._read_only:
            track_color = _mix(track_color, ink, 0.10)
        if self._read_only:
            track_color.setAlpha(170)
        if not self.isEnabled():
            track_color.setAlpha(120)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(track_color))
        p.drawRoundedRect(0, 0, w, h, radius, radius)

        # Subtle border around unselected track for crisp definition, in the
        # surface's own ink polarity instead of white-only.
        if not self._checked:
            p.setPen(QPen(QColor(ink.red(), ink.green(), ink.blue(), 70), 1.0))
            p.drawRoundedRect(0, 0, w, h, radius, radius)

        # Knob in whichever of near-white/near-black reads on the track (a
        # white knob vanished on a pale custom accent), with a hairline rim
        # so it stays defined on light tracks.
        knob_y = (h - self._knob_diameter) / 2.0
        knob_color = QColor(
            get_best_foreground_color(
                track_color.name(), dark_color="#171a21", light_color="#f7f8fa"
            )
        )
        if not self.isEnabled():
            knob_color.setAlpha(160)
        knob_rect = QRectF(
            float(self._circle_pos), knob_y, float(self._knob_diameter), float(self._knob_diameter)
        )
        p.setPen(QPen(QColor(0, 0, 0, 45), 1.0))
        p.setBrush(QBrush(knob_color))
        p.drawEllipse(knob_rect)

        # Keyboard-focus ring around the whole track (same geometry), in the
        # palette highlight the theme already contrast-adjusted.
        if self.hasFocus():
            ring = QPainterPath()
            ring.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), radius, radius)
            p.setPen(QPen(pal.color(QPalette.ColorRole.Highlight), 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(ring)
        p.end()
