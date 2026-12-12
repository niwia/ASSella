#!/usr/bin/env python3
"""Offline tests for the app-wide Balanced theme refresh (shared controls).

Drives the real shared widgets -- global stylesheet/palette, buttons, inputs,
selectors (native + ModernComboBox), sliders, tables, checkbox/radio, both
switch paints, the shared themed dialog/message box and the dialog titlebar --
offscreen in a dark and a light theme, including keyboard focus/activation.
No modal exec(), no live effects: dialogs are built, shown, clicked and closed.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_balanced_theme.py

Set ``BALANCED_SHOT_DIR=/path`` to also write a representative widget gallery
(``dark.png`` / ``light.png``) grabbed from the real widgets per theme.
"""

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="balanced-theme-config-"))
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return cond


def ratio(app, first_role, second_role):
    from utils.color_utils import get_contrast_ratio

    pal = app.palette()
    return get_contrast_ratio(
        pal.color(first_role).name(), pal.color(second_role).name()
    )


def build_gallery(app):
    """One representative panel of real shared controls (fresh per theme)."""
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QGroupBox,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QMenu,
        QProgressBar,
        QPushButton,
        QRadioButton,
        QSlider,
        QSpinBox,
        QTableWidget,
        QTableWidgetItem,
        QVBoxLayout,
        QWidget,
    )

    from ui.sizes import size_control
    from ui.widgets.custom_widgets import CheckboxSetting, Material3Switch
    from ui.widgets.modern_dropdown import ModernComboBox
    from ui.widgets.switch_toggle import SwitchToggle

    w = {}
    root = QWidget()
    root.setWindowTitle("Balanced controls")
    lay = QVBoxLayout(root)
    lay.setContentsMargins(16, 16, 16, 16)
    lay.setSpacing(12)

    lay.addWidget(QLabel("Balanced shared controls"))

    from PyQt6.QtWidgets import QLineEdit

    w["lineedit"] = QLineEdit("typed value")
    w["lineedit"].setPlaceholderText("Placeholder…")
    lay.addWidget(w["lineedit"])

    w["combo"] = QComboBox()
    w["combo"].addItems(["First option", "Second option"])
    lay.addWidget(w["combo"])

    w["modern"] = ModernComboBox(accent_color="#a1c9fd")
    w["modern"].addItems(["Modern first", "Modern second"])
    lay.addWidget(w["modern"])

    w["modern_placeholder"] = ModernComboBox()
    w["modern_placeholder"].setPlaceholderText("Pick one…")
    w["modern_placeholder"].addItems(["Alpha", "Beta"])
    w["modern_placeholder"].setCurrentIndex(-1)
    lay.addWidget(w["modern_placeholder"])

    w["modern_custom_fg"] = ModernComboBox()
    w["modern_custom_fg"].addItem("Custom ink")
    w["modern_custom_fg"].setItemData(
        0, QColor("#ff8800"), Qt.ItemDataRole.ForegroundRole
    )
    w["modern_custom_fg"].setCurrentIndex(0)
    lay.addWidget(w["modern_custom_fg"])

    w["spin"] = QSpinBox()
    w["spin"].setValue(7)
    lay.addWidget(w["spin"])

    w["slider"] = QSlider(Qt.Orientation.Horizontal)
    w["slider"].setValue(40)
    lay.addWidget(w["slider"])

    w["progress"] = QProgressBar()
    w["progress"].setValue(42)
    lay.addWidget(w["progress"])

    w["check_on"] = QCheckBox("Checked box")
    w["check_on"].setChecked(True)
    w["check_off"] = QCheckBox("Unchecked box")
    w["check_indeterminate"] = QCheckBox("Tristate box")
    w["check_indeterminate"].setTristate(True)
    w["check_indeterminate"].setCheckState(Qt.CheckState.PartiallyChecked)
    for key in ("check_on", "check_off", "check_indeterminate"):
        lay.addWidget(w[key])

    w["radio_on"] = QRadioButton("Radio one")
    w["radio_on"].setChecked(True)
    w["radio_off"] = QRadioButton("Radio two")
    lay.addWidget(w["radio_on"])
    lay.addWidget(w["radio_off"])

    btn_row = QHBoxLayout()
    w["button"] = size_control(QPushButton("Button"), "md")
    w["default_button"] = QPushButton("Default")
    w["default_button"].setDefault(True)
    w["destructive_button"] = QPushButton("Delete")
    w["destructive_button"].setProperty("destructive", True)
    w["destructive_button"].style().unpolish(w["destructive_button"])
    w["destructive_button"].style().polish(w["destructive_button"])
    w["disabled_button"] = QPushButton("Disabled")
    w["disabled_button"].setEnabled(False)
    w["toggle_button"] = QPushButton("Toggle")
    w["toggle_button"].setCheckable(True)
    w["toggle_button"].setChecked(True)
    for key in ("button", "default_button", "destructive_button", "disabled_button", "toggle_button"):
        btn_row.addWidget(w[key])
    lay.addLayout(btn_row)

    w["table"] = QTableWidget(2, 2)
    w["table"].setHorizontalHeaderLabels(["Name", "State"])
    first = QTableWidgetItem("Alpha")
    first.setFlags(first.flags() | Qt.ItemFlag.ItemIsUserCheckable)
    first.setCheckState(Qt.CheckState.Checked)
    w["table"].setItem(0, 0, first)
    w["table"].setItem(0, 1, QTableWidgetItem("Ready"))
    w["table"].setItem(1, 0, QTableWidgetItem("Beta"))
    w["table"].setItem(1, 1, QTableWidgetItem("Paused"))
    w["table"].item(1, 1).setFlags(Qt.ItemFlag.NoItemFlags)
    lay.addWidget(w["table"])

    w["switch_on"] = Material3Switch(checked=True, accent_color="#a1c9fd")
    w["switch_off"] = Material3Switch(checked=False, accent_color="#a1c9fd")
    w["switch_locked"] = Material3Switch(checked=True, accent_color="#a1c9fd")
    w["switch_locked"].setLocked(True)
    w["switch_disabled"] = Material3Switch(checked=False, accent_color="#a1c9fd")
    w["switch_disabled"].setEnabled(False)
    w["toggle_on"] = SwitchToggle(checked=True, active_color="#a1c9fd")
    w["toggle_off"] = SwitchToggle(checked=False)
    switch_row = QHBoxLayout()
    for key in ("switch_on", "switch_off", "switch_locked", "switch_disabled", "toggle_on", "toggle_off"):
        switch_row.addWidget(w[key])
    lay.addLayout(switch_row)

    w["setting"] = CheckboxSetting(
        "Enable the thing", "balanced_test_key", False, None, tooltip="Does the thing"
    )
    lay.addWidget(w["setting"])

    group = QGroupBox("Card")
    group.setLayout(QFormLayout())
    group.layout().addRow(QLabel("Inside a 12px card"))
    w["group"] = group
    lay.addWidget(group)

    w["menu"] = QMenu(root)
    act = w["menu"].addAction("Checked action")
    act.setCheckable(True)
    act.setChecked(True)
    w["menu"].addAction("Plain action")
    dis = w["menu"].addAction("Disabled action")
    dis.setEnabled(False)
    w["menu"].addSeparator()
    w["menu"].addAction("Last action")

    root.resize(560, 940)
    return root, w


def exercise(app, label, accent, background, ink_hex):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtGui import QColor, QPalette
    from PyQt6.QtWidgets import QDialog, QLabel, QWidget
    from PyQt6.QtTest import QTest

    from ui import theme as theme_mod
    from ui.dialog_titlebar import DialogTitleBar
    from ui.dialogs.themed_dialog import install_themed_frame
    from ui.dialogs.themed_message_box import StandardButton, ThemedMessageBox
    from ui.sizes import CONTROL_HEIGHT
    from utils.color_utils import get_contrast_ratio
    from utils.settings import get_settings

    print(f"\n-- {label} theme (accent {accent} on {background}) --")
    theme_mod.apply_palette(app, accent, background)
    # Mirror the real app invariant: the settings pair is what the themed
    # frame/titlebar read, and it is what apply_palette was just handed.
    _settings = get_settings()
    _settings.setValue("accent_color", accent)
    _settings.setValue("background_color", background)
    _settings.setValue("material_preset", "ocean")
    app.processEvents()

    sheet = app.styleSheet()
    check("border-radius: 8px" in sheet, "buttons/inputs use 8px radius")
    check("border-radius: 12px" in sheet, "cards/tables use 12px radius")
    check("QMenu {" in sheet and "QMenu::item:selected" in sheet, "menus are themed")
    check("QSlider::handle:horizontal" in sheet, "sliders are themed")
    check("QProgressBar::chunk" in sheet, "progress bars are themed")
    check("QComboBox {" in sheet, "combos are themed")
    check(
        "QComboBox::drop-down" not in sheet and "QComboBox::down-arrow" not in sheet,
        "native combo arrow subcontrol is left to Fusion (visible affordance)",
    )
    check(
        "QSpinBox::up-button" not in sheet and "QSpinBox::down-button" not in sheet,
        "native spin arrows are left to Fusion (visible affordance)",
    )
    check('[destructive="true"]' in sheet, "destructive button state exists")
    check("QPushButton:default" in sheet, "default button state exists")

    # Smooth shared buttons: borderless filled base (same-width
    # transparent border in every state), focus is a same-width ring
    # with Qt's jagged dotted focus rect switched off — never 2px.
    import re as _re

    _base = _re.search(r"QPushButton \{([^}]*)\}", sheet)
    check(
        _base is not None and "border: 1px solid transparent" in _base.group(1),
        "shared QPushButton base is a smooth borderless fill",
    )
    _focus = _re.search(r"QPushButton:focus \{([^}]*)\}", sheet)
    check(
        _focus is not None
        and "border: 1px solid" in _focus.group(1)
        and "outline: none" in _focus.group(1)
        and "2px" not in _focus.group(1),
        "shared QPushButton focus is an obvious same-width ring, no jagged outline",
    )
    _default = _re.search(r"QPushButton:default \{([^}]*)\}", sheet)
    check(
        _default is not None and "border: 1px solid transparent" in _default.group(1),
        "default button fill has no rough border",
    )
    check("QCheckBox:focus" in sheet, "checkbox focus cue exists")
    check(f"color: {ink_hex}" in sheet, "body text is neutral ink, not the accent")
    check(
        get_contrast_ratio(ink_hex, background) >= 4.5,
        f"neutral ink clears 4.5:1 on {background}",
    )

    # Stylesheet cache: re-applying the identical theme must not rebuild it.
    theme_mod.apply_palette(app, accent, background)
    check(app.styleSheet() == sheet, "identical re-apply reuses the cached stylesheet")
    check(theme_mod._last_applied_stylesheet == sheet, "stylesheet cache is kept")

    root, w = build_gallery(app)
    root.show()
    app.processEvents()

    check(CONTROL_HEIGHT == 30, "shared control height stays 30px")
    check(w["button"].height() == 30, "size_control gives the button 30px")

    # ---- focus + keyboard on the real controls --------------------------------
    w["lineedit"].setFocus()
    app.processEvents()
    check(w["lineedit"].hasFocus(), "line edit takes keyboard focus")

    states = []
    w["check_off"].stateChanged.connect(states.append)
    w["check_off"].setFocus()
    app.processEvents()
    QTest.keyClick(w["check_off"], Qt.Key.Key_Space)
    app.processEvents()
    check(w["check_off"].isChecked() and states == [2], "checkbox Space toggles + emits stateChanged")

    w["radio_off"].setFocus()
    app.processEvents()
    QTest.keyClick(w["radio_off"], Qt.Key.Key_Space)
    app.processEvents()
    check(w["radio_off"].isChecked(), "radio Space selects")

    toggled = []
    w["switch_off"].toggled.connect(toggled.append)
    w["switch_off"].setFocus()
    app.processEvents()
    check(w["switch_off"].hasFocus(), "Material3Switch is focusable")
    QTest.keyClick(w["switch_off"], Qt.Key.Key_Space)
    app.processEvents()
    check(w["switch_off"].isChecked() and toggled == [True], "Material3Switch Space toggles + emits toggled")

    w["switch_locked"].setFocus()
    app.processEvents()
    QTest.keyClick(w["switch_locked"], Qt.Key.Key_Space)
    app.processEvents()
    check(w["switch_locked"].isChecked(), "locked Material3Switch ignores Space (stays on)")

    toggled2 = []
    w["toggle_off"].toggled.connect(toggled2.append)
    w["toggle_off"].setFocus()
    app.processEvents()
    check(w["toggle_off"].hasFocus(), "SwitchToggle is focusable")
    QTest.keyClick(w["toggle_off"], Qt.Key.Key_Space)
    app.processEvents()
    check(w["toggle_off"].isChecked() and toggled2 == [True], "SwitchToggle Space toggles + emits toggled")

    clicks = []
    w["default_button"].clicked.connect(lambda: clicks.append(True))
    w["default_button"].setFocus()
    app.processEvents()
    QTest.keyClick(w["default_button"], Qt.Key.Key_Space)
    app.processEvents()
    check(clicks == [True], "focused default button activates on Space")

    w["combo"].setFocus()
    app.processEvents()
    before = w["combo"].currentIndex()
    QTest.keyClick(w["combo"], Qt.Key.Key_Down)
    app.processEvents()
    check(w["combo"].currentIndex() == before + 1, "native combo Down moves the selection")

    w["modern"].setFocus()
    app.processEvents()
    check(w["modern"].hasFocus(), "ModernComboBox takes keyboard focus")

    check(
        w["setting"].checkbox.accessibleName() == "Enable the thing",
        "CheckboxSetting names its switch for assistive tech",
    )

    # ---- gallery capture: reset the states the keyboard tests mutated ----------
    # (otherwise the "unchecked" box/combo/switches render in their post-test
    # toggled states and the gallery misdocuments the controls).
    w["check_off"].setChecked(False)
    w["radio_on"].setChecked(True)
    w["combo"].setCurrentIndex(0)
    w["switch_off"].setChecked(False)
    w["switch_off"]._anim.stop()
    w["switch_off"].set_thumb_pos(0.0)
    w["toggle_off"].setChecked(False, animate=False)
    w["default_button"].setFocus()
    app.processEvents()

    pix = root.grab()
    check(not pix.isNull(), f"{label}: gallery grab is not null")
    if not pix.isNull():

        def _affordance_pixels(widget):
            """Pixels in the widget's right strip differing from its interior bg."""
            img = pix.toImage()
            pos = widget.mapTo(root, QPoint(0, 0))
            x0, y0, ww, hh = pos.x(), pos.y(), widget.width(), widget.height()
            bg = img.pixelColor(x0 + 4, y0 + hh // 2)
            count = 0
            for yy in range(y0 + 3, y0 + hh - 2):
                for xx in range(x0 + ww - 22, x0 + ww - 2):
                    c = img.pixelColor(xx, yy)
                    if (
                        abs(c.red() - bg.red())
                        + abs(c.green() - bg.green())
                        + abs(c.blue() - bg.blue())
                        > 60
                    ):
                        count += 1
            return count

        check(
            _affordance_pixels(w["combo"]) >= 3,
            "native combo shows a visible dropdown arrow (pixels)",
        )
        check(
            _affordance_pixels(w["spin"]) >= 3,
            "spin box shows visible increment/decrement arrows (pixels)",
        )
        check(
            _affordance_pixels(w["modern"]) >= 3,
            "ModernComboBox shows a visible arrow (pixels)",
        )

    # ---- screenshot gallery (opt-in save) ---------------------------------------
    shot_dir = os.environ.get("BALANCED_SHOT_DIR")
    if shot_dir and not pix.isNull():
        out = Path(shot_dir).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        target = out / f"{label}.png"
        check(bool(pix.save(str(target), "PNG")), f"{label}: gallery saved to {target}")
        # Best-effort popup grab; the menu's look is pinned by the QSS checks.
        try:
            w["menu"].popup(w["button"].mapToGlobal(w["button"].rect().bottomLeft()))
            app.processEvents()
            menu_pix = w["menu"].grab()
            if not menu_pix.isNull():
                menu_pix.save(str(out / f"menu-{label}.png"), "PNG")
            w["menu"].close()
        except Exception as exc:  # offscreen popup quirks must not fail the theme test
            print(f"     (menu grab skipped: {exc})")

    # ---- shared dialogs ---------------------------------------------------------
    parent = QWidget()
    parent.accent_color = accent
    parent.background_color = background
    dlg = ThemedMessageBox(
        title="Balanced?",
        text="Proceed with the balanced refresh?",
        buttons=StandardButton.Yes | StandardButton.No,
        default_button=StandardButton.Yes,
        parent=parent,
        severity="question",
        informative="Shared controls only.",
    )
    dlg.show()
    app.processEvents()
    check(dlg.windowTitle() == "Balanced?", "message box title preserved")
    check("border-radius: 12px" in dlg.container.styleSheet(), "message box container is a 12px card")
    yes_btn = dlg._buttons[StandardButton.Yes]
    check(yes_btn.height() == CONTROL_HEIGHT, "message box buttons are 30px")
    check(yes_btn.isDefault(), "message box default button preserved")
    check(yes_btn.hasFocus(), "message box default button holds focus")
    yes_btn.click()
    app.processEvents()
    check(dlg._result_value == StandardButton.Yes, "message box click semantics preserved")
    dlg.close()
    dlg.deleteLater()
    parent.deleteLater()
    app.processEvents()

    dialog = QDialog()
    body = install_themed_frame(dialog, "Panel")
    body.addWidget(QLabel("Inside the shared frame"))
    dialog.show()
    app.processEvents()
    frame_sheet = dialog.themed_frame.styleSheet()
    expected_overlay = "0, 0, 0" if background.lower() == "#f4f4f4" else "255, 255, 255"
    check("rgba(" + expected_overlay in frame_sheet, "themed frame border follows surface polarity")
    check("border-radius: 12px" in frame_sheet, "themed frame is a 12px card")
    check(dialog.themed_title_bar.title_label.text() == "Panel", "themed frame title preserved")
    dialog.close()
    dialog.deleteLater()
    app.processEvents()

    # ---- dialog titlebar ---------------------------------------------------------
    settings = get_settings()
    settings.setValue("accent_color", accent)
    settings.setValue("background_color", background)
    settings.setValue("material_preset", "ocean")
    bar = DialogTitleBar(None, title="Bar")
    check(bar.close_btn is not None and not bar.close_btn.icon().isNull(), "titlebar close icon rendered")
    check("border-top-left-radius: 12px" in bar.styleSheet(), "titlebar matches the 12px card")
    check(
        ":hover" in bar.close_btn.styleSheet() and ":focus" in bar.close_btn.styleSheet(),
        "titlebar buttons have hover/focus states",
    )
    bar.deleteLater()
    app.processEvents()

    # ---- ModernComboBox under a stale local palette ------------------------------
    # Regression: Settings panes pin a local palette that can still say the
    # opposite polarity while the pane paints the theme surface; the combo
    # painted white text on light grey. It must follow the app palette.
    from ui.widgets.modern_dropdown import ModernComboBox

    stale = ModernComboBox()
    stale.addItem("Stable")
    if label == "light":
        stale.setPalette(QPalette(QColor("#111318"), QColor("#f7f8fa")))
    else:
        stale.setPalette(QPalette(QColor("#f4f4f4"), QColor("#171a21")))
    root.layout().addWidget(stale)
    stale.show()
    app.processEvents()
    img = root.grab().toImage()
    pos = stale.mapTo(root, QPoint(0, 0))
    sx, sy, sw, sh = pos.x(), pos.y(), stale.width(), stale.height()
    bg = img.pixelColor(sx + sw - 40, sy + sh // 2)
    text_pixels = 0
    for yy in range(sy + sh // 2 - 6, sy + sh // 2 + 7):
        for xx in range(sx + 8, sx + 90):
            c = img.pixelColor(xx, yy)
            if abs(c.red() - bg.red()) + abs(c.green() - bg.green()) + abs(c.blue() - bg.blue()) > 60:
                text_pixels += 1
    check(
        text_pixels >= 5,
        "ModernComboBox text follows the app palette under a stale local palette",
    )
    stale.deleteLater()
    app.processEvents()

    root.close()
    root.deleteLater()
    app.processEvents()


def main() -> int:
    from PyQt6.QtGui import QPalette
    from PyQt6.QtWidgets import QApplication

    from ui import theme as theme_mod
    from utils.color_utils import get_contrast_ratio

    app = QApplication.instance() or QApplication([])

    print("\n-- palette contrast for hostile custom accents --")
    for accent, background in (
        ("#ffd60a", "#f4f4f4"),   # pale yellow on light
        ("#1d4ed8", "#111318"),   # navy on charcoal
        ("#00ff88", "#111318"),   # neon on charcoal
        ("#ff5500", "#f4f4f4"),   # orange on light
    ):
        theme_mod.apply_palette(app, accent, background)
        pal = app.palette()
        text_ratio = get_contrast_ratio(
            pal.color(QPalette.ColorRole.Text).name(), background
        )
        link_ratio = get_contrast_ratio(
            pal.color(QPalette.ColorRole.Link).name(), background
        )
        hl_ratio = get_contrast_ratio(
            pal.color(QPalette.ColorRole.HighlightedText).name(),
            pal.color(QPalette.ColorRole.Highlight).name(),
        )
        check(text_ratio >= 4.5, f"{accent} on {background}: text {text_ratio:.1f}:1 >= 4.5")
        check(link_ratio >= 4.5, f"{accent} on {background}: link {link_ratio:.1f}:1 >= 4.5")
        check(hl_ratio >= 4.5, f"{accent} on {background}: highlighted text {hl_ratio:.1f}:1 >= 4.5")

    exercise(app, "dark", "#a1c9fd", "#111318", "#f7f8fa")
    exercise(app, "light", "#a1c9fd", "#f4f4f4", "#171a21")

    print("\n-- titlebar accent adjustment --")
    from ui.dialog_titlebar import DialogTitleBar
    from utils.settings import get_settings

    settings = get_settings()
    settings.setValue("material_preset", "ocean")
    settings.setValue("background_color", "#f4f4f4")
    settings.setValue("accent_color", "#ffd60a")
    bar = DialogTitleBar(None, title="Bar")
    bar.update_accent_color("#ffd60a")
    sheet = bar.title_label.styleSheet().lower()
    check("#ffd60a" not in sheet, "pale yellow title is adjusted to a readable shade on light")
    bar.update_accent_color("#00ff88")
    settings.setValue("background_color", "#111318")
    bar.update_style()
    bar.update_accent_color("#00ff88")
    check("#00ff88" in bar.title_label.styleSheet().lower(), "readable accent is used exact on dark")
    bar.deleteLater()
    app.processEvents()

    print("\n-- seasonal checkbox art preserved --")
    candy_unlit = SRC_DIR / "res" / "christmas" / "candy_square_unlit.svg"
    candy_lit = SRC_DIR / "res" / "christmas" / "candy_square_lit.svg"
    settings.setValue("material_preset", "christmas")
    settings.setValue("accent_color", "#e63946")
    settings.setValue("background_color", "#0c1311")
    theme_mod.apply_palette(app, "#e63946", "#0c1311")
    christmas_sheet = app.styleSheet()
    check(candy_unlit.is_file() and candy_lit.is_file(), "christmas indicator art exists")
    check("candy_square_lit" in christmas_sheet, "christmas lit indicator still themed")
    check("#f1f5f9" in christmas_sheet, "christmas snow-white text preserved")
    check("#f4c97a" in christmas_sheet, "christmas gold focus preserved")

    settings.setValue("material_preset", "ocean")
    settings.setValue("theme_checkbox_unlit", str(candy_unlit))
    settings.setValue("theme_checkbox_lit", str(candy_lit))
    theme_mod.apply_palette(app, "#a1c9fd", "#111318")
    check("candy_square_unlit" in app.styleSheet(), "custom indicator art still honoured")
    settings.setValue("theme_checkbox_unlit", "")
    settings.setValue("theme_checkbox_lit", "")
    theme_mod.apply_palette(app, "#a1c9fd", "#111318")
    app.processEvents()

    print()
    if _failures:
        print(f"FAILED {len(_failures)} of {PASSED + len(_failures)} checks:")
        for label in _failures:
            print(f"  - {label}")
        return 1
    print(f"All {PASSED} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
