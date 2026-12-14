import logging
from datetime import datetime
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

from ui.widgets.elided_label import ElidedLabel

if TYPE_CHECKING:
    from ui.widgets.simplified_terminal import SimplifiedTerminalWidget

# Shared height with UpdateItemWidget (updates_panel.ROW_HEIGHT) so both
# dashboard columns scan as one aligned list rhythm (indicator + name +
# muted secondary, plus the Ach/DRM line when present).
ROW_HEIGHT = 52


def _valid_qcolor(value) -> QColor:
    color = QColor(str(value)) if value else QColor("#111318")
    return color if color.isValid() else QColor("#111318")


def _resolve_theme(parent_terminal, explicit_bg=None, explicit_accent=None):
    """(background, accent) from explicit args, the terminal/window, or settings.

    ``parent_terminal`` may be a terminal widget, a window, ``None``, or a
    legacy colour string passed positionally as the accent.
    """
    bg = explicit_bg
    accent = explicit_accent
    candidates = []
    if isinstance(parent_terminal, str):
        if not accent and parent_terminal.startswith("#"):
            accent = parent_terminal
    elif parent_terminal is not None:
        candidates.append(parent_terminal)
        main_window = getattr(parent_terminal, "main_window", None)
        if main_window is not None:
            candidates.append(main_window)
    for candidate in candidates:
        if not bg:
            value = getattr(candidate, "background_color", None)
            if isinstance(value, str) and value:
                bg = value
        if not accent:
            value = getattr(candidate, "accent_color", None)
            if isinstance(value, str) and value:
                accent = value
    if not bg or not accent:
        try:
            from utils.settings import get_settings

            settings = get_settings()
            if not bg:
                bg = settings.value("background_color", "#111318", type=str)
            if not accent:
                accent = settings.value("accent_color", "#C06C84", type=str)
        except Exception:
            logging.getLogger(__name__).debug("Could not read activity theme settings", exc_info=True)
    return str(bg or "#111318"), str(accent or "#C06C84")


class _StatColorElidedLabel(ElidedLabel):
    """ElidedLabel that two-tones its stat-word prefix across resizes.

    ``full_text`` stays the plain combined string (accessible text and
    existing consumers unchanged); only the visible rendering wraps
    the stat-word prefix in the stat colour, the detail in muted.
    """

    def __init__(self, text="", parent=None):
        self._stat_word = ""
        self._stat_color = None
        self._detail_color = None
        super().__init__(text, parent=parent)

    def set_stat_colors(self, word, stat_color, detail_color):
        self._stat_word = word or ""
        self._stat_color = stat_color
        self._detail_color = detail_color
        self._update_elided()

    def _update_elided(self):
        self.setTextFormat(Qt.TextFormat.PlainText)
        super()._update_elided()
        word = getattr(self, "_stat_word", "")
        stat = getattr(self, "_stat_color", None)
        detail = getattr(self, "_detail_color", None)
        if not word or not stat or not detail:
            return
        visible = self.text()
        if not visible.startswith(word):
            return
        from html import escape

        rich = (
            f'<span style="color: {stat};">{escape(word)}</span>'
            f'<span style="color: {detail};">{escape(visible[len(word):])}</span>'
        )
        self.setTextFormat(Qt.TextFormat.RichText)
        QLabel.setText(self, rich)


class RecentActivityItemWidget(QFrame):
    """One flat history row. Clickable for games, static for workshop."""
    def __init__(
        self,
        entry: dict,
        parent_terminal=None,
        accent_color=None,
        background_color=None,
        background=None,
    ):
        super().__init__()
        self.entry = entry
        self.parent_terminal = parent_terminal
        appid_val = str(entry.get("appid", "")).strip()
        self.appid = appid_val
        self.is_game = bool(appid_val and appid_val.isdigit() and appid_val.lower() != "workshop")
        self._theme_key = None
        self._bg, self._accent = _resolve_theme(
            parent_terminal, background_color or background, accent_color
        )
        self.accent_color = self._accent
        self.lbl = None
        self.text_label = None
        self.indicator_lbl = None
        self.sub_lbl = None
        self.ach_lbl = None
        self.time_lbl = None

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFixedHeight(ROW_HEIGHT)
        self._init_ui()

    def _init_ui(self):
        t = self.entry.get("timestamp", 0)
        entry_dt = datetime.fromtimestamp(t)
        now_dt = datetime.now()
        if entry_dt.date() == now_dt.date():
            time_str = entry_dt.strftime('%H:%M')
        else:
            time_str = entry_dt.strftime('%b %d, %H:%M')

        from ui.dialogs.gamelibrary import format_game_display_name
        game_name = self.entry.get('game_name', 'Unknown')
        game_data = {"game_name": game_name, "appid": self.appid}
        display_name = format_game_display_name(game_data)

        # Themed at render time (apply_theme): keep the status word and the
        # trailing detail separate so a canvas change only re-renders colour.
        # The secondary line follows the reference shape ("Updated · 1,000 B
        # in 10 s") and carries the success/failure state in text (mirrored
        # in the accessible name below) — there is no marker glyph/gutter.
        self._stat_word = ""
        self._stat_detail = ""
        success = self.entry.get("success", True)
        if not success:
            self._stat_word = "Installation failed"
        else:
            dl_size = self.entry.get("download_size", 0)
            total_size = self.entry.get("total_size", 0)
            uncompressed_size = self.entry.get("uncompressed_download_size", 0)
            if dl_size > 0:
                # Imported here rather than at module scope: simplified_terminal
                # imports this module, so a top-level import would be circular.
                # The formatters are static, so this is safe at call time.
                from ui.widgets.simplified_terminal import SimplifiedTerminalWidget
                size_str = SimplifiedTerminalWidget._format_size(dl_size)
                dur_str = SimplifiedTerminalWidget._format_duration(self.entry.get("download_duration", 0))
                speed_str = SimplifiedTerminalWidget._format_speed(self.entry.get("avg_speed", 0))

                is_patch = False
                if total_size > 0:
                    if 0 < uncompressed_size < total_size * 0.95:
                        is_patch = True
                    elif dl_size < total_size * 0.65:
                        is_patch = True

                if is_patch:
                    tot_str = SimplifiedTerminalWidget._format_size(total_size)
                    self._stat_word = "Updated"
                    self._stat_detail = f" · {size_str} patch ({tot_str}) in {dur_str} · {speed_str}"
                else:
                    self._stat_word = "Updated"
                    self._stat_detail = f" · {size_str} in {dur_str} · {speed_str}"
            elif total_size > 0:
                from ui.widgets.simplified_terminal import SimplifiedTerminalWidget
                tot_str = SimplifiedTerminalWidget._format_size(total_size)
                dur_str = SimplifiedTerminalWidget._format_duration(self.entry.get("download_duration", 0))
                self._stat_word = "Updated"
                self._stat_detail = f" · Up to date ({tot_str}) in {dur_str}"
            elif self.entry.get("handed_off"):
                self._stat_word = "Handed off to Steam"
            else:
                self._stat_word = "Updated"
                self._stat_detail = " · Zip file"

        ach_status = self.entry.get("ach_status", "Skipped")
        steamless_status = self.entry.get("steamless_status", "Skipped")
        hide_ach_drm = (
            str(ach_status).strip().lower() == "skipped"
            and str(steamless_status).strip().lower() == "skipped"
        )
        self._ach_text = (
            "" if hide_ach_drm else f"Ach: {ach_status} • DRM: {steamless_status}"
        )
        self._display_name = display_name
        self._time_str = time_str
        self._stat_failed = not success
        raw_kind = self.entry.get("kind")
        self._kind = (
            str(raw_kind).strip().lower()
            if isinstance(raw_kind, str) and str(raw_kind).strip()
            else None
        )

        from ui.widgets.elided_label import ElidedLabel

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 4, 10, 4)
        row.setSpacing(10)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        lbl = ElidedLabel(display_name)
        self.lbl = lbl
        lbl.setStyleSheet("border: none; background: transparent;")
        text_col.addWidget(lbl)

        self.sub_lbl = _StatColorElidedLabel(f"{self._stat_word}{self._stat_detail}")
        self.text_label = self.sub_lbl
        self.sub_lbl.setStyleSheet("border: none; background: transparent;")
        text_col.addWidget(self.sub_lbl)

        self.ach_lbl = ElidedLabel(self._ach_text)
        self.ach_lbl.setStyleSheet("border: none; background: transparent;")
        self.ach_lbl.setVisible(bool(self._ach_text))
        text_col.addWidget(self.ach_lbl)
        row.addLayout(text_col, 1)

        self.time_lbl = QLabel(time_str)
        self.time_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        self.time_lbl.setStyleSheet("border: none; background: transparent;")
        row.addWidget(self.time_lbl, 0, Qt.AlignmentFlag.AlignTop)

        # Success/failure lives in the subtitle text; mirror it (with the
        # game name) for assistive tech since there is no marker glyph.
        _state_text = f"{self._stat_word}{self._stat_detail}".strip()
        self.setAccessibleName(f"{display_name}: {_state_text}")
        self.setAccessibleDescription(_state_text)

        if self.is_game:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setToolTip(f"Click to open Game Details for {game_name}")
        self.apply_theme(self._bg, self._accent)

    def _apply_colors(self, bg: QColor, accent: str) -> None:
        """Style each label with colours readable on ``bg``."""
        if getattr(self, "lbl", None) is None:
            return
        from ui.theme import _mix, _readable_on
        from utils.color_utils import get_raised_surface_tokens

        toks = get_raised_surface_tokens(bg.name())
        ink = toks["ink"]
        muted_hex = _readable_on(_mix(bg, QColor(ink), 0.62), bg, 4.5).name()
        self.lbl.setStyleSheet(
            f"color: {ink}; font-weight: 600; font-size: 9.5pt;"
            " border: none; background: transparent;"
        )
        self.sub_lbl.setStyleSheet(
            f"color: {muted_hex}; font-size: 8.5pt;"
            " border: none; background: transparent;"
        )
        # Stat word colour by kind (detail stays muted). Entries without
        # a kind keep the legacy all-muted rendering (stat == detail).
        stat_hex = muted_hex
        kind = getattr(self, "_kind", None)
        if kind:
            from utils.color_utils import get_semantic_colors

            sem_key = {
                "installed": "success",
                "updated": "success",
                "verified": "info",
                "handed_off": "warning",
                "transferred": "warning",
                "failed": "error",
            }.get(kind)
            if sem_key:
                stat_hex = _readable_on(
                    QColor(get_semantic_colors(accent)[sem_key]), bg, 4.5
                ).name()
        self._stat_color_hex = stat_hex
        self._detail_color_hex = muted_hex
        if hasattr(self.sub_lbl, "set_stat_colors"):
            self.sub_lbl.set_stat_colors(
                getattr(self, "_stat_word", ""), stat_hex, muted_hex
            )
        self.ach_lbl.setStyleSheet(
            f"color: {muted_hex}; font-size: 8pt;"
            " border: none; background: transparent;"
        )
        self.time_lbl.setStyleSheet(
            f"color: {muted_hex}; font-size: 8.5pt;"
            " border: none; background: transparent;"
        )

    def apply_theme(self, background_color=None, accent_color=None) -> None:
        """Restyle this row for the canvas/accent (cached; cheap to re-call)."""
        bg_str, accent_str = _resolve_theme(
            getattr(self, "parent_terminal", None),
            background_color,
            accent_color,
        )
        # An explicit background wins over the resolved settings chain.
        if background_color:
            bg_str = str(background_color)
        if accent_color:
            accent_str = str(accent_color)
        key = (bg_str, accent_str)
        if getattr(self, "_theme_key", None) == key:
            return
        self._theme_key = key
        self._bg, self._accent = bg_str, accent_str
        self.accent_color = accent_str
        bg = _valid_qcolor(bg_str)
        self._apply_colors(bg, accent_str)

        from utils.color_utils import surface_overlay_rgb

        overlay = surface_overlay_rgb(bg.name())
        if self.is_game:
            self.setStyleSheet(f"""
                RecentActivityItemWidget {{
                    background-color: transparent;
                    border: 1px solid transparent;
                    border-radius: 10px;
                }}
                RecentActivityItemWidget:hover {{
                    background-color: rgba({overlay}, 0.06);
                    border: 1px solid rgba({overlay}, 0.14);
                }}
            """)
        else:
            self.setStyleSheet(
                "RecentActivityItemWidget { background-color: transparent; border: none; }"
            )

    def update_style(self) -> None:
        """Qt theme-refresh hook: re-resolve the canvas and restyle."""
        # Bypass the cache: a theme change may keep the same colours while
        # the parent chain now resolves differently.
        self._theme_key = None
        self.apply_theme()

    def mousePressEvent(self, event):
        if self.is_game and event.button() == Qt.MouseButton.LeftButton:
            if self.parent_terminal and hasattr(self.parent_terminal, "_open_game_details"):
                self.parent_terminal._open_game_details(self.appid)
            event.accept()
        else:
            super().mousePressEvent(event)
