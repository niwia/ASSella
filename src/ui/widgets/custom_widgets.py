import logging
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

from PyQt6.QtCore import QEasingCurve, QPropertyAnimation, QRectF, Qt, pyqtProperty, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPalette, QPen
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ui.theme import _mix, _readable_on


def _palette_ink(widget: QWidget):
    """(window, ink) for ``widget`` from its palette -- no settings reads.

    The palette Text ink wins when it already contrasts with the window
    (theme.apply_palette guarantees this); otherwise the WCAG-best neutral
    ink for the window is derived, so un-themed light/dark surfaces both
    stay legible.
    """
    from utils.color_utils import get_best_foreground_color, get_contrast_ratio

    pal = widget.palette()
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
    return window, ink


def _rgba_css(color: QColor, alpha: float) -> str:
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha})"


class Material3Switch(QWidget):
    """
    A 100% specification-compliant Material 3 Switch component.
    Features smooth thumb sliding animation, morphing thumb diameter, and checkmark icon.
    """

    toggled = pyqtSignal(bool)
    stateChanged = pyqtSignal(int)

    def __init__(
        self, checked: bool = False, accent_color: str = "#7ab3ff", parent=None
    ):
        super().__init__(parent)
        self.setFixedSize(46, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # Keyboard-operable: a switch that can only be clicked is unreachable
        # by Tab; StrongFocus + Space/Enter handling below keeps the existing
        # toggled/stateChanged semantics identical for mouse and keys.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._checked = checked
        self._locked = False
        self._hovered = False
        self.accent_color = QColor(accent_color)
        self._thumb_pos = 1.0 if checked else 0.0

        self._anim = QPropertyAnimation(self, b"thumb_pos", self)
        self._anim.setDuration(160)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def set_accent_color(self, hex_color: str):
        self.accent_color = QColor(hex_color)
        self.update()

    def setLocked(self, locked: bool):
        if self._locked != locked:
            self._locked = locked
            if locked:
                self.setCursor(Qt.CursorShape.ForbiddenCursor)
            else:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.update()

    def isLocked(self) -> bool:
        return self._locked

    def get_thumb_pos(self) -> float:
        return self._thumb_pos

    def set_thumb_pos(self, pos: float):
        self._thumb_pos = pos
        self.update()

    thumb_pos = pyqtProperty(float, get_thumb_pos, set_thumb_pos)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool):
        if self._checked != checked:
            self._checked = checked
            self._anim.stop()
            self._anim.setStartValue(self._thumb_pos)
            self._anim.setEndValue(1.0 if checked else 0.0)
            self._anim.start()
            self.toggled.emit(checked)
            self.stateChanged.emit(2 if checked else 0)

    def mousePressEvent(self, event):
        if self._locked:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.setChecked(not self._checked)
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        if (
            not self._locked
            and self.isEnabled()
            and event.key()
            in (Qt.Key.Key_Space, Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Select)
        ):
            self.setChecked(not self._checked)
            event.accept()
        else:
            super().keyPressEvent(event)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self.update()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self.update()
        super().focusOutEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        W = 44.0
        H = 24.0
        x_off = (self.width() - W) / 2.0
        y_off = (self.height() - H) / 2.0
        rect = QRectF(x_off, y_off, W, H)

        t = self._thumb_pos  # 0.0 (off) to 1.0 (on)

        # 1. Base Track & Thumb Colors, derived from the actual window surface
        # (palette only): the off track/thumb step toward the neutral ink, the
        # on track is the accent nudged to 3:1 against the window so a pale
        # custom accent still reads as a filled track on a light surface.
        window, ink = _palette_ink(self)
        accent_track = _readable_on(self.accent_color, window, 3.0)
        off_track = _mix(window, ink, 0.16)
        track_bg = _mix(off_track, accent_track, t)
        track_bg.setAlpha(int(210 * (1 - t) + 255 * t))

        if t > 0.5:
            # best of near-white / near-black on the (possibly ensured) track
            from utils.color_utils import get_contrast_ratio

            light_c, dark_c = QColor("#f7f8fa"), QColor("#171a21")
            thumb_color = light_c if get_contrast_ratio(
                light_c.name(), accent_track.name()
            ) >= get_contrast_ratio(dark_c.name(), accent_track.name()) else dark_c
        else:
            thumb_color = _mix(window, ink, 0.55)

        if self._hovered and not self._locked and self.isEnabled():
            track_bg = _mix(track_bg, thumb_color if t > 0.5 else ink, 0.10)
            track_bg.setAlpha(int(210 * (1 - t) + 255 * t))

        if not self.isEnabled():
            track_bg.setAlpha(110)
            thumb_color = QColor(thumb_color.red(), thumb_color.green(), thumb_color.blue(), 150)

        check_icon_color = accent_track

        # If locked, run track, thumb, and checkmark colors through get_grayscale_color (saturation = 0, full opacity)
        if self._locked:
            from utils.color_utils import get_grayscale_color

            track_bg = QColor(get_grayscale_color(track_bg.name()))
            thumb_color = QColor(get_grayscale_color(thumb_color.name()))
            check_icon_color = QColor(
                get_grayscale_color(self.accent_color.name())
            )

        # 2. Paint Track
        painter.setBrush(QBrush(track_bg))
        if t > 0.01 and t < 0.99:
            border_col = _mix(window, ink, 0.45)
            border_col.setAlpha(int(255 * (1 - t)))
            painter.setPen(QPen(border_col, 2))
        elif t <= 0.01:
            painter.setPen(QPen(_mix(window, ink, 0.45), 2))
        else:
            painter.setPen(Qt.PenStyle.NoPen)

        path = QPainterPath()
        path.addRoundedRect(rect, 12, 12)
        painter.drawPath(path)

        # 3. Paint Thumb Circle (interpolates position & size)
        thumb_diameter = 12.0 + 6.0 * t
        thumb_x = (x_off + 6.0) + (20.0 - 6.0) * t
        thumb_y = y_off + (H - thumb_diameter) / 2.0

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(thumb_color))
        painter.drawEllipse(
            QRectF(thumb_x, thumb_y, thumb_diameter, thumb_diameter)
        )

        # 4. Checkmark Icon inside thumb when checked (t > 0.8)
        if t > 0.8:
            check_pen = QPen(check_icon_color, 2)
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(check_pen)

            tc_x = thumb_x + thumb_diameter / 2.0
            tc_y = thumb_y + thumb_diameter / 2.0
            check_path = QPainterPath()
            check_path.moveTo(tc_x - 3.5, tc_y)
            check_path.lineTo(tc_x - 1, tc_y + 2.5)
            check_path.lineTo(tc_x + 3.5, tc_y - 2.5)
            painter.drawPath(check_path)

        # 5. Keyboard-focus ring around the whole track (same geometry).
        if self.hasFocus():
            ring = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
            ring_path = QPainterPath()
            ring_path.addRoundedRect(ring, 12, 12)
            painter.setPen(QPen(_readable_on(self.accent_color, window, 4.5), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(ring_path)


class CheckboxSetting(QWidget):
    """A Material 3 Switch setting row with label + description on the left and switch control on the far right."""

    stateChanged = pyqtSignal(int)
    toggled = pyqtSignal(bool)

    def __init__(
        self,
        text: str,
        setting_key: str,
        default_value: bool,
        parent_widget: Optional[QWidget] = None,
        tooltip: Optional[str] = None,
        show_description: bool = True,
    ):
        super().__init__(
            None
        )  # Pass None to super() so Qt doesn't position at top-left (0,0) before layout placement!
        self.setting_key = setting_key
        self.default_value = default_value

        layout = QHBoxLayout(self)
        layout.setContentsMargins(2, 4, 2, 4)
        layout.setSpacing(12)

        # Left Text Block (Label stacked above Description)
        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(2)

        self.label = QLabel(text)
        self.label.setStyleSheet(self._label_css())
        self.label.setWordWrap(True)
        text_box.addWidget(self.label)

        ac = "#7ab3ff"
        if parent_widget and hasattr(parent_widget, "accent_color"):
            ac = parent_widget.accent_color

        self.checkbox = Material3Switch(checked=False, accent_color=ac)
        self.checkbox.setAccessibleName(text)
        if tooltip:
            self.checkbox.setAccessibleDescription(tooltip)

        # Initialize checked state from settings when parent_widget provided
        if parent_widget and hasattr(parent_widget, "settings"):
            current_value = parent_widget.settings.value(
                setting_key, default_value, type=bool
            )
            self.checkbox.setChecked(current_value)

        self.checkbox.stateChanged.connect(self.stateChanged.emit)
        self.checkbox.toggled.connect(self.toggled.emit)

        self._original_tooltip = tooltip
        self.desc_label = None
        if tooltip:
            if show_description:
                self.desc_label = QLabel(tooltip)
                self.desc_label.setStyleSheet(self._desc_css(0.62))
                self.desc_label.setWordWrap(True)
                text_box.addWidget(self.desc_label)
            self.setToolTip(tooltip)

        layout.addLayout(text_box, 1)
        layout.addWidget(self.checkbox)

    def _label_css(self, alpha: float = 1.0) -> str:
        # Ink follows the actual palette surface (near-black on light themes,
        # near-white on dark) instead of a hard-coded white that vanished on
        # light backgrounds.
        _, ink = _palette_ink(self)
        color = ink.name() if alpha >= 1.0 else _rgba_css(ink, alpha)
        return (
            f"color: {color}; font-size: 9.5pt; font-weight: 500; "
            "border: none; background: transparent;"
        )

    def _desc_css(self, alpha: float = 0.62) -> str:
        _, ink = _palette_ink(self)
        return (
            f"color: {_rgba_css(ink, alpha)}; font-size: 8.5pt; font-weight: 400; "
            "border: none; background: transparent;"
        )

    def isChecked(self) -> bool:
        return self.checkbox.isChecked()

    def setChecked(self, value: bool) -> None:
        self.checkbox.setChecked(value)

    def setLocked(self, locked: bool, lock_reason: Optional[str] = None):
        self._locked = locked
        self.checkbox.setLocked(locked)
        if locked:
            self.label.setStyleSheet(self._label_css())
            if lock_reason:
                self.setToolTip(lock_reason)
                if self.desc_label:
                    self.desc_label.setText(lock_reason)
                    self.desc_label.setStyleSheet(self._desc_css(0.72))
        else:
            self.label.setStyleSheet(self._label_css())
            if hasattr(self, "_original_tooltip") and self._original_tooltip:
                self.setToolTip(self._original_tooltip)
                if self.desc_label:
                    self.desc_label.setText(self._original_tooltip)
                    self.desc_label.setStyleSheet(self._desc_css(0.62))

    def isLocked(self) -> bool:
        return getattr(self, "_locked", False)

    def setEnabled(self, enabled: bool) -> None:
        super().setEnabled(enabled)
        self.checkbox.setEnabled(enabled)
        if enabled:
            self.label.setStyleSheet(self._label_css())
            if self.desc_label:
                self.desc_label.setStyleSheet(self._desc_css(0.62))
            if not getattr(self, "_locked", False):
                self.checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.label.setStyleSheet(self._label_css(0.38))
            if self.desc_label:
                self.desc_label.setStyleSheet(self._desc_css(0.25))
            self.checkbox.setCursor(Qt.CursorShape.ForbiddenCursor)

    def setToolTip(self, text: Optional[str]):
        super().setToolTip(text or "")
        self.label.setToolTip(text or "")
        self.checkbox.setToolTip(text or "")
        self.checkbox.setAccessibleDescription(text or "")
        if self.desc_label and text:
            self.desc_label.setText(text)


class FontSelectionDialog(QDialog):
    def __init__(self, initial_font: QFont, parent=None):
        super().__init__(parent)
        try:
            from ui.theme import register_application_fonts

            register_application_fonts()
        except Exception as e:
            logger.debug("[FontSelectionDialog] Could not register application fonts: %s", e)

        from ui.dialogs.themed_dialog import install_themed_frame

        self.setWindowTitle("Select Font")
        self.setMinimumWidth(400)
        self.resize(400, 290)

        _, _ink = _palette_ink(self)
        self.setStyleSheet(f"""
            QLabel[form_label="true"] {{
                color: {_ink.name()};
                font-size: 9.5pt;
            }}
            QSpinBox {{
                background-color: {_rgba_css(_ink, 0.07)};
                border: 1px solid {_rgba_css(_ink, 0.22)};
                border-radius: 8px;
                color: {_ink.name()};
                padding: 5px 8px;
                font-size: 9.5pt;
            }}
            QSpinBox:focus {{
                border: 1px solid {_ink.name()};
            }}
            QSpinBox:disabled {{
                background-color: {_rgba_css(_ink, 0.03)};
                color: {_rgba_css(_ink, 0.38)};
            }}
        """)

        layout = install_themed_frame(
            self, margins=(16, 16, 16, 16), spacing=12
        )

        form_layout = QFormLayout()
        form_layout.setSpacing(10)

        lbl_f = QLabel("Font:", self)
        lbl_f.setProperty("form_label", True)
        from ui.widgets.modern_dropdown import (
            ModernComboBox,
            ModernFontComboBox,
        )

        self.font_combo = ModernFontComboBox(self)
        if initial_font and initial_font.family():
            if initial_font.family().lower() in (
                "trixiecyrg-plain",
                "trixiecyrg-plain regular",
                "trixie",
            ):
                initial_font = QFont("Open Sans", initial_font.pointSize())
            self.font_combo.setCurrentFont(initial_font)
        form_layout.addRow(lbl_f, self.font_combo)

        lbl_s = QLabel("Style:", self)
        lbl_s.setProperty("form_label", True)
        self.style_combo = ModernComboBox(self)
        self.style_combo.addItems(["Normal", "Bold", "Italic", "Bold Italic"])

        if initial_font.bold() and initial_font.italic():
            self.style_combo.setCurrentIndex(3)
        elif initial_font.bold():
            self.style_combo.setCurrentIndex(1)
        elif initial_font.italic():
            self.style_combo.setCurrentIndex(2)
        else:
            self.style_combo.setCurrentIndex(0)

        form_layout.addRow(lbl_s, self.style_combo)

        lbl_sz = QLabel("Size (pt):", self)
        lbl_sz.setProperty("form_label", True)
        self.size_spin = QSpinBox(self)
        self.size_spin.setRange(6, 72)
        self.size_spin.setValue(
            initial_font.pointSize() if initial_font.pointSize() > 0 else 10
        )
        form_layout.addRow(lbl_sz, self.size_spin)

        layout.addLayout(form_layout)

        preview_group = QVBoxLayout()
        preview_title = QLabel("Preview:", self)
        _, _preview_ink = _palette_ink(self)
        preview_title.setStyleSheet(
            f"color: {_rgba_css(_preview_ink, 0.55)}; font-size: 8.5pt;"
        )
        self.preview_label = QLabel(
            "Pack my box with five dozen liquor jugs. 1234567890", self
        )
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setWordWrap(True)

        preview_group.addWidget(preview_title)
        preview_group.addWidget(self.preview_label)
        layout.addLayout(preview_group)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        _, _btn_ink = _palette_ink(self)
        self.button_box.setStyleSheet(f"""
            QPushButton {{
                background-color: {_rgba_css(_btn_ink, 0.07)};
                border: 1px solid {_rgba_css(_btn_ink, 0.22)};
                border-radius: 8px;
                color: {_btn_ink.name()};
                padding: 6px 16px;
                font-weight: 500;
            }}
            QPushButton:hover {{
                background-color: {_rgba_css(_btn_ink, 0.13)};
            }}
            QPushButton:pressed {{
                background-color: {_rgba_css(_btn_ink, 0.18)};
            }}
            QPushButton:focus {{
                border: 1px solid {_btn_ink.name()};
            }}
            QPushButton:disabled {{
                background-color: {_rgba_css(_btn_ink, 0.03)};
                color: {_rgba_css(_btn_ink, 0.38)};
            }}
        """)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        self.font_combo.currentFontChanged.connect(self.update_preview)
        self.style_combo.currentIndexChanged.connect(self.update_preview)
        self.size_spin.valueChanged.connect(self.update_preview)

        self.update_preview()

    def update_preview(self):
        font = self.get_selected_font()
        self.preview_label.setFont(font)
        weight = "bold" if font.bold() else "normal"
        style = "italic" if font.italic() else "normal"
        _, _ink = _palette_ink(self)
        self.preview_label.setStyleSheet(
            f"background-color: {_rgba_css(_ink, 0.04)}; "
            f"border: 1px dashed {_rgba_css(_ink, 0.18)}; "
            f"border-radius: 8px; padding: 12px; min-height: 48px; color: {_ink.name()}; "
            f"font-family: '{font.family()}'; font-size: {font.pointSize()}pt; "
            f"font-weight: {weight}; font-style: {style};"
        )

    def get_selected_font(self) -> QFont:
        font = self.font_combo.currentFont()
        font.setPointSize(self.size_spin.value())
        style = self.style_combo.currentText()
        if style == "Bold":
            font.setBold(True)
            font.setItalic(False)
        elif style == "Italic":
            font.setBold(False)
            font.setItalic(True)
        elif style == "Bold Italic":
            font.setBold(True)
            font.setItalic(True)
        else:
            font.setBold(False)
            font.setItalic(False)
        return font

    @staticmethod
    def get_font(initial_font: QFont, parent=None) -> Tuple[QFont, bool]:
        dialog = FontSelectionDialog(initial_font, parent)
        result = dialog.exec()
        if result == QDialog.DialogCode.Accepted:
            return dialog.get_selected_font(), True
        return initial_font, False