import logging
import os

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout

logger = logging.getLogger(__name__)

# Shared height with RecentActivityItemWidget so both dashboard columns
# scan as one aligned list rhythm (tile + name + muted secondary line).
ROW_HEIGHT = 52

# Leading artwork tile (reference rows): a rounded square at the row's
# left, showing cached header artwork when available and an accent-pastel
# initial tile otherwise. Content always reserves the tile slot.
TILE_SIZE = 38
TILE_INSET = 6
TILE_GAP = 10
TILE_RESERVE = TILE_INSET + TILE_SIZE + TILE_GAP
# Back-compat names for older imports/tests.
THUMB_HEIGHT = TILE_SIZE
THUMB_INSET = TILE_INSET
THUMB_GAP = TILE_GAP


def _thumbnail_width(pixmap) -> int:
    """Tile slot is square now; kept for older callers."""
    if pixmap is None or pixmap.isNull() or pixmap.height() <= 0:
        return 0
    return TILE_SIZE


def _cover_tile(pixmap):
    """Centre-crop `pixmap` to the square tile (cover), or None."""
    if pixmap is None or pixmap.isNull():
        return None
    scaled = pixmap.scaled(
        TILE_SIZE,
        TILE_SIZE,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    sx = max(0, (scaled.width() - TILE_SIZE) // 2)
    sy = max(0, (scaled.height() - TILE_SIZE) // 2)
    return scaled.copy(sx, sy, TILE_SIZE, TILE_SIZE)


def _valid_qcolor(value) -> QColor:
    color = QColor(str(value)) if value else QColor("#111318")
    return color if color.isValid() else QColor("#111318")


def _resolve_background(parent_widget, explicit=None) -> str:
    """Canvas colour for a row: explicit > ancestor window > settings > dark."""
    if explicit:
        return str(explicit)
    seen = set()
    widget = parent_widget
    while widget is not None and id(widget) not in seen:
        seen.add(id(widget))
        bg = getattr(widget, "background_color", None)
        if isinstance(bg, str) and bg:
            return bg
        main_window = getattr(widget, "main_window", None)
        if main_window is not None and main_window is not widget and id(main_window) not in seen:
            bg = getattr(main_window, "background_color", None)
            if isinstance(bg, str) and bg:
                return bg
            seen.add(id(main_window))
            widget = main_window
            continue
        parent_fn = getattr(widget, "parent", None)
        widget = parent_fn() if callable(parent_fn) else None
    try:
        from utils.settings import get_settings

        return str(get_settings().value("background_color", "#111318", type=str) or "#111318")
    except Exception:
        return "#111318"


def _resolve_accent(parent_widget, explicit=None) -> str:
    if explicit:
        return str(explicit)
    seen = set()
    widget = parent_widget
    while widget is not None and id(widget) not in seen:
        seen.add(id(widget))
        value = getattr(widget, "accent_color", None)
        if isinstance(value, str) and value:
            return value
        main_window = getattr(widget, "main_window", None)
        if main_window is not None and main_window is not widget and id(main_window) not in seen:
            seen.add(id(main_window))
            widget = main_window
            continue
        parent_fn = getattr(widget, "parent", None)
        widget = parent_fn() if callable(parent_fn) else None
    return ""



class UpdatesPanel(QFrame):
    """Container panel for pending updates with optional animated Wired background when empty."""

    def __init__(self, terminal_widget, parent=None):
        super().__init__(parent)
        self.terminal_widget = terminal_widget
        self._origins_movie = None
        self._setup_origins_movie()

    def _setup_origins_movie(self):
        try:
            settings = getattr(self.terminal_widget, "settings", None)
            if not settings:
                from utils.settings import get_settings
                settings = get_settings()
            if settings and settings.value("remember_origins", False, type=bool):
                from utils.paths import get_jumpscare_gif
                gif_path = (
                    get_jumpscare_gif("171258.gif")
                    or get_jumpscare_gif("lain4.gif")
                    or get_jumpscare_gif("lain3.gif")
                )
                if gif_path and os.path.exists(gif_path):
                    from PyQt6.QtGui import QMovie
                    if not self._origins_movie or self._origins_movie.fileName() != gif_path:
                        self._origins_movie = QMovie(gif_path)
                        self._origins_movie.frameChanged.connect(self.update)
                        self._origins_movie.start()
                    return
            if self._origins_movie:
                self._origins_movie.stop()
                self._origins_movie = None
        except Exception:
            self._origins_movie = None

    def showEvent(self, event):
        super().showEvent(event)
        self._setup_origins_movie()

    def paintEvent(self, event):
        super().paintEvent(event)
        from PyQt6.QtGui import QPainter, QMovie, QPainterPath, QLinearGradient, QBrush
        from PyQt6.QtCore import QRectF
        if hasattr(self, "_origins_movie") and self._origins_movie and self._origins_movie.state() == QMovie.MovieState.Running:
            if getattr(self.terminal_widget, "_total_updates", 0) == 0:
                painter = QPainter(self)
                current_pixmap = self._origins_movie.currentPixmap()
                if not current_pixmap.isNull():
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

                    rect = self.rect()
                    # Clip to rounded card corners so image fills seamlessly
                    path = QPainterPath()
                    path.addRoundedRect(QRectF(rect), 6.0, 6.0)
                    painter.setClipPath(path)

                    # Scale using KeepAspectRatioByExpanding (Cover mode) to eliminate cut-off side gaps
                    scaled_pixmap = current_pixmap.scaled(
                        self.size(),
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation
                    )
                    x = (self.width() - scaled_pixmap.width()) // 2
                    y = (self.height() - scaled_pixmap.height()) // 2

                    painter.setOpacity(0.20)
                    painter.drawPixmap(x, y, scaled_pixmap)

                    # Soft horizontal edge vignette blending into the canvas
                    # (theme-aware: near-black edges vanish on light themes).
                    vignette = QLinearGradient(0, 0, self.width(), 0)
                    _mw = getattr(self.terminal_widget, "main_window", None)
                    bg_col = _valid_qcolor(
                        getattr(_mw, "background_color", None)
                        or _resolve_background(self.terminal_widget)
                    )
                    vignette.setColorAt(0.0, QColor(bg_col.red(), bg_col.green(), bg_col.blue(), 90))
                    vignette.setColorAt(0.12, QColor(bg_col.red(), bg_col.green(), bg_col.blue(), 0))
                    vignette.setColorAt(0.88, QColor(bg_col.red(), bg_col.green(), bg_col.blue(), 0))
                    vignette.setColorAt(1.0, QColor(bg_col.red(), bg_col.green(), bg_col.blue(), 90))

                    painter.setOpacity(0.4)
                    painter.fillPath(path, QBrush(vignette))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "terminal_widget") and self.terminal_widget:
            main_win = getattr(self.terminal_widget, "main_window", None)
            if main_win and hasattr(main_win, "position_update_all_btn"):
                main_win.position_update_all_btn()

def _build_faded_artwork(pixmap, target_size):
    """Scale artwork to cover target_size and apply a smooth S-curve left fade."""
    from ui.widgets.artwork_fade import build_faded_artwork

    return build_faded_artwork(
        pixmap,
        target_size,
        direction="fade_in_right",
        fade_start=0.0,
        fade_end=0.72,
        start_alpha=0,
        peak_alpha=225,
        end_alpha=238,
        edge_alpha=200,
        edge_span=0.16,
    )


class UpdateItemWidget(QFrame):
    """One row of the pending-updates list.

    A row can carry a badge ("AT0-M", "Awaiting Hubcap Key") and an action
    button ("Sync Keys"). Steam-managed (AT0-M) games are never downloaded by
    ASSella - Steam does that - so their action syncs the decryption keys
    into SLSsteam instead of queueing a DepotDownloader job.
    """

    def __init__(
        self,
        appid,
        name,
        accent_color,
        parent=None,
        badge_text: str = "",
        badge_color: str = "#CE93D8",
        action_text: str = "",
        action_callback=None,
        action_tooltip: str = "",
        background_color=None,
        background=None,
    ):
        super().__init__(parent)
        self.appid = appid
        self.name = name
        self.accent_color = accent_color
        self.badge_color = badge_color
        self.pixmap = None
        self._scaled_pixmap = None
        self.badge = None
        self.action_btn = None
        self._theme_key = None
        self._row_bg = _valid_qcolor(
            _resolve_background(parent, background_color or background)
        )
        self._row_hover_bg = QColor(self._row_bg)
        self._row_separator = QColor(255, 255, 255, 22)
        self._tile_bg = QColor("#CE93D8")
        self._tile_ink = QColor("#171a21")

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setFixedHeight(ROW_HEIGHT)

        from utils.image_fetcher import ImageFetcher
        cache_path = ImageFetcher.get_cache_path(appid)
        if cache_path.exists():
            from PyQt6.QtGui import QPixmap
            self.pixmap = QPixmap(str(cache_path))
        elif appid and appid not in ("0", "N/A", "unknown"):
            def _on_img_fetched(data):
                from PyQt6 import sip
                if sip.isdeleted(self):
                    return
                if data:
                    from PyQt6.QtGui import QPixmap
                    pm = QPixmap()
                    if pm.loadFromData(data) and not pm.isNull():
                        self.pixmap = pm
                        self._scaled_pixmap = None
                        # Reserve the thumbnail slot for late-arriving
                        # artwork (no-op until _row_layout exists; the
                        # post-layout reservation below covers that case).
                        self._apply_thumbnail_reservation()
                        self.update()
            url = ImageFetcher.get_header_image_url(appid)
            self._img_fetcher = ImageFetcher(url, parent=self)
            self._img_fetcher.finished.connect(_on_img_fetched)
            self._img_fetcher.start()

        lay = QHBoxLayout(self)
        self._row_layout = lay
        # Left margin reserves the painted tile slot (its artwork/initial
        # is drawn in paintEvent); text starts clear of it in every state.
        lay.setContentsMargins(TILE_RESERVE, 4, 10, 4)
        lay.setSpacing(8)

        from ui.widgets.elided_label import ElidedLabel

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        self.lbl = ElidedLabel(str(name))
        self.lbl.setStyleSheet("font-size: 9.5pt; font-weight: 600; background: transparent; border: none;")
        text_col.addWidget(self.lbl)

        self.sub_lbl = QLabel("Update available")
        self.sub_lbl.setStyleSheet("font-size: 8.5pt; background: transparent; border: none;")
        text_col.addWidget(self.sub_lbl)
        lay.addLayout(text_col, 1)

        if badge_text:
            self.badge = QLabel(badge_text)
            self.badge.setStyleSheet("font-size: 8pt; font-weight: bold; border-radius: 7px; padding: 1px 6px;")
            self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)

        if action_text:
            from PyQt6.QtWidgets import QPushButton
            self.action_btn = QPushButton(action_text, self)
            self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.action_btn.setFixedHeight(26)
            self.action_btn.setToolTip(action_tooltip or action_text)
            self.action_btn.setStyleSheet("font-weight: 600; font-size: 8.5pt;")
            if action_callback is not None:
                self.action_btn.clicked.connect(
                    lambda _checked=False, cb=action_callback: cb(self.appid)
                )
            lay.addWidget(self.action_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.apply_theme(
            _resolve_background(parent, background_color or background), accent_color
        )

    def _apply_thumbnail_reservation(self) -> None:
        """Back-compat no-op: the tile slot is always reserved now (the
        pastel initial shows until artwork arrives), so late artwork
        never shifts the row content. Kept for the async fetch callback.
        """
        return

    def apply_theme(self, background_color=None, accent_color=None) -> None:
        """Restyle this row for the canvas/accent (cached; cheap to re-call)."""
        bg = _valid_qcolor(
            background_color
            or _resolve_background(self.parent(), None)
            or self._row_bg.name()
        )
        accent = str(accent_color or self.accent_color or "#C06C84")
        key = (bg.name(), accent, str(getattr(self, "badge_color", "")))
        if getattr(self, "_theme_key", None) == key:
            return
        self._theme_key = key
        self.accent_color = accent

        from ui.theme import _mix, _readable_on
        from utils.color_utils import (
            get_best_foreground_color,
            get_raised_surface_tokens,
            surface_overlay_rgb,
        )

        toks = get_raised_surface_tokens(bg.name())
        ink = toks["ink"]
        overlay = surface_overlay_rgb(bg.name())
        muted_hex = _readable_on(_mix(bg, QColor(ink), 0.62), bg, 4.5).name()
        self._row_bg = QColor(bg)
        self._row_hover_bg = _mix(bg, QColor(ink), 0.06)
        self._row_hover_bg.setAlpha(110)
        _ov_r, _ov_g, _ov_b = (int(part) for part in overlay.split(","))
        self._row_separator = QColor(_ov_r, _ov_g, _ov_b, 36)
        self._row_separator_hover = QColor(_ov_r, _ov_g, _ov_b, 70)

        self.setStyleSheet(
            "UpdateItemWidget { background: transparent; border: none; }"
        )
        # Accent pastel for the no-artwork tile: the accent lightened
        # toward white, with the best-contrast ink on top of it.

        self._tile_bg = _mix(_valid_qcolor(accent), QColor("#FFFFFF"), 0.62)
        self._tile_ink = QColor(
            get_best_foreground_color(
                self._tile_bg.name(), dark_color="#171a21", light_color="#f7f8fa"
            )
        )
        if getattr(self, "lbl", None) is not None:
            self.lbl.setStyleSheet(
                f"color: {ink}; font-size: 9.5pt; font-weight: 600;"
                " background: transparent; border: none;"
            )
        if getattr(self, "sub_lbl", None) is not None:
            self.sub_lbl.setStyleSheet(
                f"color: {muted_hex}; font-size: 8.5pt;"
                " background: transparent; border: none;"
            )
        if getattr(self, "badge", None) is not None:
            badge_color = str(getattr(self, "badge_color", "#CE93D8") or "#CE93D8")
            badge_ink = _readable_on(_valid_qcolor(badge_color), bg, 4.5).name()
            self.badge.setStyleSheet(
                f"color: {badge_ink}; font-size: 8pt; font-weight: bold;"
                f"background: rgba({overlay}, 0.08); border: 1px solid {badge_color};"
                "border-radius: 7px; padding: 1px 6px;"
            )
        if getattr(self, "action_btn", None) is not None:
            # Smooth filled pill (reference row actions): translucent
            # fills step on hover/press behind a same-width transparent
            # border; focus fills a step and gains a same-width readable
            # accent border (radius-following, no jagged dotted rect).
            accent_ink = _readable_on(_valid_qcolor(accent), bg, 4.5).name()
            self.action_btn.setStyleSheet(
                f"QPushButton {{ background-color: rgba({overlay}, 0.05); color: {accent_ink};"
                " border: 1px solid transparent; border-radius: 13px;"
                " font-weight: 600; font-size: 8.5pt; padding-left: 12px; padding-right: 12px; }"
                f"QPushButton:hover {{ background-color: rgba({overlay}, 0.12); border: 1px solid transparent; }}"
                f"QPushButton:pressed {{ background-color: rgba({overlay}, 0.18); border: 1px solid transparent; }}"
                f"QPushButton:focus {{ background-color: rgba({overlay}, 0.12); border: 1px solid {accent_ink}; outline: none; }}"
                f"QPushButton:disabled {{ color: {muted_hex}; background-color: rgba({overlay}, 0.04); border: 1px solid transparent; }}"
            )
        self.update()

    def update_style(self) -> None:
        """Qt theme-refresh hook: re-resolve the canvas/accent and restyle."""
        # Bypass the cache key on the row itself: resolve fresh from the
        # window chain (falling back to the construction accent).
        self._theme_key = None
        self.apply_theme(
            _resolve_background(self.parent(), None),
            _resolve_accent(self.parent(), None) or getattr(self, "accent_color", None),
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            appid = self.appid

            def _open():
                try:
                    main_win = None
                    p = self.parent()
                    while p:
                        if hasattr(p, "game_manager"):
                            main_win = p
                            break
                        p = p.parent()
                    if not main_win:
                        from PyQt6.QtWidgets import QApplication
                        for w in QApplication.topLevelWidgets():
                            if hasattr(w, "game_manager"):
                                main_win = w
                                break
                    if main_win:
                        if hasattr(main_win, "open_game_library"):
                            main_win.open_game_library(show_details_for_appid=str(appid))
                        else:
                            from ui.dialogs.gamelibrary import GameLibraryDialog
                            dlg = GameLibraryDialog(main_win, show_details_for_appid=str(appid))
                            dlg.exec()
                except Exception as e:
                    logger.error(f"Failed to open game library/details for update item {appid}: {e}")

            from PyQt6.QtCore import QTimer
            QTimer.singleShot(0, _open)
            event.accept()
        else:
            super().mousePressEvent(event)

    def enterEvent(self, event):
        super().enterEvent(event)
        from PyQt6 import sip
        if not sip.isdeleted(self):
            self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        from PyQt6 import sip
        if not sip.isdeleted(self):
            self.update()

    def paintEvent(self, event):
        from PyQt6.QtGui import QBrush, QFont, QLinearGradient, QPainter, QPainterPath
        from PyQt6.QtCore import QRect, QRectF

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = self.rect()
        hovered = self.underMouse()
        # No opaque row rectangle: the rounded list container behind the
        # rows owns the fill; a row only tints itself (rounded) on hover.
        if hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(getattr(self, "_row_hover_bg", QColor(self._row_bg)))
            painter.drawRoundedRect(
                QRectF(rect).adjusted(2, 2, -2, -2), 10.0, 10.0
            )

        # Restored right-edge artwork layer (pre-d654266): cover-scaled
        # art right-aligned at ~0.20 opacity behind the text (badge and
        # action button are child widgets and paint above this), with a
        # horizontal vignette over the art rect darkening its left
        # (name) side into the canvas.  Separate cache from the leading
        # tile's square crop so neither clobbers the other.
        if self.pixmap and not self.pixmap.isNull():
            natural_w = int(
                rect.height() * (self.pixmap.width() / max(self.pixmap.height(), 1))
            )
            target_w = min(rect.width(), max(natural_w, int(rect.width() * 0.65)))
            target_rect = QRect(rect.width() - target_w, 0, target_w, rect.height())
            cover = getattr(self, "_right_cover_pixmap", None)
            if (
                cover is None
                or cover.size() != target_rect.size()
                or getattr(self, "_right_cover_source", None) is not self.pixmap
            ):
                scaled = self.pixmap.scaled(
                    target_rect.size(),
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation,
                )
                sx = max(0, (scaled.width() - target_rect.width()) // 2)
                sy = max(0, (scaled.height() - target_rect.height()) // 2)
                cover = scaled.copy(sx, sy, target_rect.width(), target_rect.height())
                self._right_cover_pixmap = cover
                self._right_cover_source = self.pixmap
            if cover is not None and not cover.isNull():
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(rect).adjusted(2, 2, -2, -2), 10.0, 10.0)
                painter.setClipPath(clip)
                painter.setOpacity(0.20)
                painter.drawPixmap(target_rect, cover)
                painter.setOpacity(1.0)
                bg = getattr(self, "_row_bg", QColor("#111318"))
                vignette = QLinearGradient(
                    float(target_rect.left()), 0.0, float(target_rect.right()), 0.0
                )
                vignette.setColorAt(
                    0.0, QColor(bg.red(), bg.green(), bg.blue(), 235)
                )
                vignette.setColorAt(
                    0.45, QColor(bg.red(), bg.green(), bg.blue(), 90)
                )
                vignette.setColorAt(1.0, QColor(bg.red(), bg.green(), bg.blue(), 0))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(vignette))
                painter.drawRect(target_rect)
                painter.restore()

        # Leading tile only when there is no right-edge artwork layer
        # (pre-d654266 style: art right, name left on the vignette).
        if not (self.pixmap and not self.pixmap.isNull()):
            tile = QRect(
                TILE_INSET,
                max(0, (rect.height() - TILE_SIZE) // 2),
                TILE_SIZE,
                TILE_SIZE,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(getattr(self, "_tile_bg", QColor("#CE93D8")))
            painter.drawRoundedRect(QRectF(tile), 10.0, 10.0)
            initial = "?"
            for ch in str(getattr(self, "name", "") or ""):
                if ch.isalpha():
                    initial = ch.upper()
                    break
            font = QFont(painter.font())
            font.setBold(True)
            font.setPixelSize(17)
            painter.setFont(font)
            painter.setPen(getattr(self, "_tile_ink", QColor("#171a21")))
            painter.drawText(tile, Qt.AlignmentFlag.AlignCenter, initial)

        painter.setClipping(False)
        # Hairline separator under the row, inside the list container.
        sep_color = (
            getattr(self, "_row_separator_hover", QColor(255, 255, 255, 70))
            if hovered
            else getattr(self, "_row_separator", QColor(255, 255, 255, 22))
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(sep_color)
        painter.drawRect(rect.x() + 12, rect.bottom(), max(0, rect.width() - 24), 1)
