"""
Custom UI widgets for GameDetailsDialogV2.
"""

import logging

from PyQt6.QtCore import Qt, QSize, QPropertyAnimation, pyqtProperty, pyqtSignal, QEvent
from PyQt6.QtGui import QColor, QGuiApplication, QPainter, QLinearGradient, QPalette
from PyQt6.QtWidgets import (
    QWidget,
    QPushButton,
    QLabel,
    QHBoxLayout,
    QVBoxLayout,
    QSizePolicy,
)
from ui.widgets.modern_dropdown import ModernComboBox

logger = logging.getLogger(__name__)


class SwitchToggle(QWidget):
    stateChanged = pyqtSignal(bool)

    def __init__(self, parent=None, active_color="#4CAF50", bg_color="#333340", circle_color="#FFFFFF"):
        super().__init__(parent)
        self.setFixedSize(36, 16)
        self._checked = False
        self._active_color = QColor(active_color)
        self._bg_color = QColor(bg_color)
        self._circle_color = QColor(circle_color)
        self._circle_pos = 2
        self._animation = QPropertyAnimation(self, b"circle_pos", self)
        self._animation.setDuration(110)

    @pyqtProperty(int)
    def circle_pos(self):
        return self._circle_pos

    @circle_pos.setter
    def circle_pos(self, pos):
        self._circle_pos = pos
        self.update()

    def isChecked(self):
        return self._checked

    def setChecked(self, checked):
        if self._checked != checked:
            self._checked = checked
            self._animation.setEndValue(20 if checked else 2)
            self._animation.start()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self.setChecked(not self._checked)
            self.stateChanged.emit(self._checked)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        if not self.isEnabled():
            p.setBrush(QColor("#222226"))
        elif self._checked:
            p.setBrush(self._active_color)
        else:
            p.setBrush(self._bg_color)
        p.drawRoundedRect(0, 0, self.width(), self.height(), 8, 8)
        p.setBrush(QColor("#444448") if not self.isEnabled() else self._circle_color)
        p.drawEllipse(self._circle_pos, 2, 12, 12)


class CenteredComboBox(ModernComboBox):
    """Shared ModernComboBox with centred text (Game Details branch picker)."""

    def __init__(self, parent=None):
        super().__init__(parent, centered=True)


class HeroBanner(QWidget):
    """Compact header art: fades from solid bg on left → art visible on right.

    Empty art is the frameless window's drag surface (the title strip it
    replaced is gone): press-drag moves the window, double-click toggles
    maximize — the same behaviour DialogTitleBar offered. Child badges and
    buttons keep their own clicks. The scaled cover is cached per size, so
    the collapse animation repaints without rescaling the pixmap per frame.
    """
    def __init__(self, bg_hex="#1a1a1e", parent=None):
        super().__init__(parent)
        self._px = None
        self._scaled = None
        self._scaled_key = None
        c = QColor(bg_hex) if bg_hex.startswith("#") else QColor("#1a1a1e")
        self._r, self._g, self._b = c.red(), c.green(), c.blue()

    def set_pixmap(self, px):
        self._px = px
        self._scaled = None
        self._scaled_key = None
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            self._drag_start_pos = event.globalPosition().toPoint() - window.frameGeometry().topLeft()
            handle = window.windowHandle()
            # Offscreen has no system move; the manual move below covers it.
            if handle is not None and QGuiApplication.platformName() != "offscreen":
                handle.startSystemMove()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton and hasattr(self, "_drag_start_pos"):
            window = self.window()
            if not window.isMaximized():
                window.move(event.globalPosition().toPoint() - self._drag_start_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            if window.isMaximized():
                window.showNormal()
            else:
                window.showMaximized()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QColor(self._r, self._g, self._b))
        if self._px and not self._px.isNull() and w > 0 and h > 0:
            key = (w, h, round(self.devicePixelRatioF() * 100))
            if self._scaled_key != key:
                self._scaled_key = key
                self._scaled = self._px.scaled(QSize(w, h),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
            sc = self._scaled
            sx = max(0, (sc.width() - w) // 2)
            sy = max(0, (sc.height() - h) // 2)
            p.drawPixmap(0, 0, sc, sx, sy, w, h)
        grad = QLinearGradient(0, 0, w, 0)
        r, g, b = self._r, self._g, self._b
        grad.setColorAt(0.0,  QColor(r, g, b, 255))
        grad.setColorAt(0.45, QColor(r, g, b, 220))
        grad.setColorAt(0.75, QColor(r, g, b, 100))
        grad.setColorAt(1.0,  QColor(r, g, b, 20))
        p.fillRect(0, 0, w, h, grad)


class MaterialTile(QPushButton):
    """A premium Material You quick-settings-like tile button.

    ``row_mode`` renders the flat settings-row variant used by the Game
    Details Info tab: transparent fill, label + state text left, switch
    knob right (no solid accent fill when checked).
    """
    def __init__(self, title, subtext, parent=None, is_toggle=True, icon_char=None, row_mode=False):
        super().__init__(parent)
        self.setCheckable(is_toggle)
        self.row_mode = bool(row_mode)
        self.setFixedHeight(56 if self.row_mode else 50)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title = title
        self.subtext = subtext
        self.icon_char = icon_char
        # The dialog this tile is drawn on, so its ink can follow that surface's
        # light/dark polarity instead of assuming a dark background.
        self._surface_source = parent

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)

        # Optional leading icon
        if icon_char:
            self.icon_lbl = QLabel(icon_char)
            self.icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.icon_lbl.setStyleSheet("font-size: 12pt; font-weight: bold; background: transparent;")
            layout.addWidget(self.icon_lbl)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(1)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.title_lbl = QLabel(title)
        self.title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _init_tokens = self._surface_tokens()
        self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {_init_tokens['ink']}; background: transparent;")

        self.sub_lbl = QLabel(subtext)
        self.sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {_init_tokens['ink_muted']}; background: transparent;")

        text_layout.addWidget(self.title_lbl)
        text_layout.addWidget(self.sub_lbl)
        layout.addLayout(text_layout, 1)

        if self.row_mode:
            layout.setContentsMargins(2, 6, 2, 6)
            text_layout.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.knob = _Knob(self)
            layout.addWidget(self.knob, 0, Qt.AlignmentFlag.AlignVCenter)

    def _surface_tokens(self):
        """Ink/overlay tokens for the surface this tile is drawn on.

        Re-derived on every call, so picking a new background is reflected the next
        time the tile is refreshed without needing a rebuild."""
        from utils.color_utils import get_raised_surface_tokens
        surface = getattr(self._surface_source, "background_color", None)
        if not surface:
            try:
                from utils.settings import get_settings
                surface = get_settings().value("background_color", "#111318")
            except Exception as e:
                logger.debug(f"Could not read the background colour setting: {e}")
                surface = "#111318"
        return get_raised_surface_tokens(surface)

    def _apply_disabled_ink(self, tokens):
        _tsize = "9.5pt" if getattr(self, "row_mode", False) else "8.5pt"
        self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: {_tsize}; color: {tokens['ink_disabled']}; background: transparent;")
        self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {tokens['ink_subtle']}; background: transparent;")
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def update_state(self, checked, accent_color, active_sub="Active", inactive_sub="Inactive", custom_color=None):
        from utils.color_utils import get_best_foreground_color
        bg_color = custom_color if custom_color else accent_color
        text_color = get_best_foreground_color(bg_color, dark_color="#121214", light_color="#FFFFFF")
        tokens = self._surface_tokens()
        self._is_active = checked
        self._current_text_color = text_color

        if getattr(self, "row_mode", False):
            # Flat settings row: no fill in either state; the knob on the
            # right carries the state (accent when on).
            self._current_text_color = tokens["ink"]
            self.setChecked(bool(checked))
            self.setStyleSheet(f"""
                QPushButton {{ background: transparent; border: none; }}
                QPushButton:hover {{ background: {tokens['tint']}; }}
                QPushButton:pressed {{ background: {tokens['tint_hover']}; }}
                QPushButton:focus {{ background: {tokens['tint_hover']}; border: none; }}
                QPushButton:disabled {{ background: transparent; border: none; }}
            """)
            self.title_lbl.setStyleSheet(f"font-weight: 600; font-size: 10pt; color: {tokens['ink']}; background: transparent;")
            self.sub_lbl.setStyleSheet(f"font-size: 8.5pt; color: {tokens['ink_muted']}; background: transparent;")
            self.sub_lbl.setText(active_sub if checked else inactive_sub)
            if hasattr(self, "knob"):
                self.knob.on = bool(checked)
                self.knob.color = QColor(bg_color)
                self.knob.dim = not self.isEnabled()
                self.knob.update()
            if not self.isEnabled():
                self._apply_disabled_ink(tokens)
            return

        if checked:
            self.setChecked(True)
            self.setStyleSheet(f"""
                QPushButton {{
                    background-color: {bg_color};
                    border: none;
                    border-radius: 8px;
                }}
                QPushButton:disabled {{
                    background-color: {tokens['tint_disabled']};
                    border: 1px solid {tokens['border_disabled']};
                }}
                QPushButton:focus {{
                    border: 1px solid {text_color};
                }}
            """)
            self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {text_color}; background: transparent;")
            self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {text_color}; opacity: 0.85; background: transparent;")
            self.sub_lbl.setText(active_sub)
            if hasattr(self, "icon_lbl"):
                self.icon_lbl.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {text_color}; background: transparent;")
        else:
            self.setChecked(False)
            self.setStyleSheet(f"""
                QPushButton {{
                    background-color: {tokens['tint']};
                    border: 1px solid {tokens['border']};
                    border-radius: 8px;
                }}
                QPushButton:hover {{
                    background-color: {tokens['tint_hover']};
                    border-color: {tokens['border_hover']};
                }}
                QPushButton:pressed {{
                    background-color: {tokens['tint_hover']};
                    border-color: {tokens['border']};
                }}
                QPushButton:focus {{
                    border: 1px solid {tokens['border_hover']};
                }}
                QPushButton:disabled {{
                    background-color: {tokens['tint_disabled']};
                    border: 1px solid {tokens['border_disabled']};
                }}
            """)
            self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {tokens['ink']}; background: transparent;")
            self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {tokens['ink_muted']}; background: transparent;")
            self.sub_lbl.setText(inactive_sub)
            if hasattr(self, "icon_lbl"):
                self.icon_lbl.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {tokens['ink_faint']}; background: transparent;")

        if not self.isEnabled():
            self._apply_disabled_ink(tokens)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            if getattr(self, "row_mode", False) and hasattr(self, "knob"):
                self.knob.dim = not self.isEnabled()
                self.knob.update()
            tokens = self._surface_tokens()
            if not self.isEnabled():
                self._apply_disabled_ink(tokens)
            else:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
                if getattr(self, "_is_active", False) and hasattr(self, "_current_text_color"):
                    tc = self._current_text_color
                    self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {tc}; background: transparent;")
                    self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {tc}; opacity: 0.85; background: transparent;")
                else:
                    self.title_lbl.setStyleSheet(f"font-weight: bold; font-size: 8.5pt; color: {tokens['ink']}; background: transparent;")
                    self.sub_lbl.setStyleSheet(f"font-size: 7.5pt; font-style: italic; color: {tokens['ink_muted']}; background: transparent;")


class _Knob(QWidget):
    """The little switch drawn inside a SwitchTile."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(28, 16)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.on = False
        self.color = QColor("#a1c9fd")
        self.dim = False

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        track = QColor(self.color) if self.on else QColor(255, 255, 255, 46)
        if self.dim:
            track.setAlpha(70)
        p.setBrush(track)
        p.drawRoundedRect(0, 0, 28, 16, 8, 8)
        p.setBrush(QColor("#121214") if self.on else QColor(230, 230, 235, 120 if self.dim else 255))
        p.drawEllipse(14 if self.on else 2, 2, 12, 12)


class SwitchTile(MaterialTile):
    """Compact on/off pill: a switch and a label. Same API as MaterialTile
    (setChecked / update_state / clicked / title_lbl / sub_lbl), so the
    existing SLSonline / Netsock / EOS logic drives it unchanged."""

    def __init__(self, title, subtext="", parent=None, is_toggle=True, row_mode=False):
        super().__init__(title, subtext, parent, is_toggle=is_toggle, row_mode=row_mode)
        self.setFixedHeight(34)
        lay = self.layout()
        lay.setContentsMargins(10, 0, 12, 0)
        lay.setSpacing(8)
        if row_mode and hasattr(self, "knob"):
            # Reuse the row-mode knob MaterialTile already placed at the
            # right; the Info tab moves it (it starts left here, as before).
            lay.removeWidget(self.knob)
            lay.insertWidget(0, self.knob, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self.knob = _Knob(self)
            lay.insertWidget(0, self.knob, 0, Qt.AlignmentFlag.AlignVCenter)
        self.sub_lbl.setVisible(False)
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        return QSize(self.title_lbl.sizeHint().width() + 70, 34)

    def update_state(self, checked, accent_color, active_sub="Active", inactive_sub="Inactive", custom_color=None):
        tokens = self._surface_tokens()
        self._is_active = checked
        self._current_text_color = tokens["ink"]
        self.setChecked(bool(checked))
        self.sub_lbl.setText(active_sub if checked else inactive_sub)
        self.knob.on = bool(checked)
        self.knob.color = QColor(custom_color or accent_color)
        self.knob.dim = not self.isEnabled()
        self.knob.update()
        if getattr(self, "row_mode", False):
            self.setStyleSheet(f"""
                QPushButton {{ background: transparent; border: none; }}
                QPushButton:hover {{ background: {tokens['tint']}; }}
                QPushButton:pressed {{ background: {tokens['tint_hover']}; }}
                QPushButton:focus {{ background: {tokens['tint_hover']}; border: none; }}
                QPushButton:disabled {{ background: transparent; border: none; }}
            """)
            self.title_lbl.setStyleSheet(f"font-weight: 600; font-size: 10pt; color: {tokens['ink']}; background: transparent;")
            self.sub_lbl.setStyleSheet(f"font-size: 8.5pt; color: {tokens['ink_muted']}; background: transparent;")
        else:
            self.setStyleSheet(f"""
                QPushButton {{ background-color: {tokens['tint']}; border: 1px solid {tokens['border']}; border-radius: 8px; }}
                QPushButton:hover {{ background-color: {tokens['tint_hover']}; border-color: {tokens['border_hover']}; }}
                QPushButton:pressed {{ background-color: {tokens['tint_hover']}; border-color: {tokens['border']}; }}
                QPushButton:focus {{ border: 1px solid {tokens['border_hover']}; }}
                QPushButton:disabled {{ background-color: {tokens['tint_disabled']}; border: 1px solid {tokens['border_disabled']}; }}
            """)
            self.title_lbl.setStyleSheet(f"font-weight: 600; font-size: 8.5pt; color: {tokens['ink']}; background: transparent;")
        if not self.isEnabled():
            self._apply_disabled_ink(tokens)

    def setChecked(self, checked):  # noqa: N802 - keep the knob in step with plain setChecked calls too
        super().setChecked(checked)
        if hasattr(self, "knob"):
            self.knob.on = bool(checked)
            self.knob.update()

    def changeEvent(self, event):
        super().changeEvent(event)
        if hasattr(self, "knob") and event.type() == QEvent.Type.EnabledChange:
            self.knob.dim = not self.isEnabled()
            self.knob.update()
