"""Downloads preview widget (Balanced layout, Stage 5).

A presentation-only ``QWidget`` driven by the exact micro-interface used by
the standalone demo/tests:

* ``DownloadsPreview(parent=None, *, background="#111318", accent="#a1c9fd")``
* ``render(state)``            -- paint a ``core.download_status`` snapshot
* ``set_active(name, subtitle="", detail="", *, appid=None)``
* ``set_queue(rows)``          -- ``(name, action)`` pairs or
  ``(name, action, appid)`` triples, rendered numbered
* ``pause_requested`` / ``cancel_requested`` -- no-arg signals
* ``settings_requested`` -- idle-banner signal, shown only when the host
  opts in via ``set_idle_actions_enabled(True)``

The widget owns no job lifecycle: callers feed it plain strings and
immutable status snapshots, and learn about button presses only through the
signals.  ``render()`` never rebuilds the queue and never touches artwork,
so queue rows stay perfectly stable while progress/speed update.  Artwork
is cache-only: a valid AppID is resolved through the existing
``ImageFetcher`` RAM/disk caches (never the network, never a write), decoded
as a bounded ``QImage`` on a worker pool, and only turned into a pixmap
during painting on the GUI thread.  Repeated progress calls with the same
AppID reuse the decoded image without further I/O, and the abstract
gradient remains the fallback for missing/corrupt artwork.

Visual hierarchy follows the approved mockup: a "Downloads" heading with the
speed (accent down-arrow) at the right, a rounded, subtly elevated active
card (abstract mountain-gradient thumbnail, accent phase label, strong
title, muted subtitle, slim rounded accent progress, detail/percent row and
inline Pause/Resume + Cancel), then an "Up next (n)" list of compact
numbered rows with distinct gradient thumbnails and right-aligned actions.

Colours are derived from ``background``/``accent`` so light themes stay
legible: on a light background the accent is darkened where it carries small
text until it meets a 4.5:1 contrast target, while on the default dark
background the supplied accent is used unchanged.  The idle panorama is the
only moving part: its star flecks drift and twinkle smoothly on a bounded timer
that runs only while the banner is visible and reduced motion is off, and a
tick repaints only the star sky (the static panorama is cached).
"""

import logging
import math
import re
from collections import OrderedDict
from pathlib import Path

from PyQt6.QtCore import (
    QByteArray,
    QBuffer,
    QIODevice,
    QObject,
    QPointF,
    QRect,
    QRectF,
    QRunnable,
    QThreadPool,
    QTimer,
    Qt,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt6.QtWidgets import (
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core import download_status
from ui.widgets.elided_label import ElidedLabel
from ui.widgets.starfield import StarField, fleck_color, prefers_reduced_motion
from utils.text_format import format_size

# Distinct, harmonious thumbnail gradients for queue rows (cycled by index).
_THUMB_PALETTES = (
    ("#1d3557", "#4ea5d9"),
    ("#264653", "#2a9d8f"),
    ("#3b2d5c", "#9b7ede"),
    ("#5c2e3e", "#e07a5f"),
    ("#144552", "#56c2a3"),
    ("#53351f", "#ddb892"),
    ("#22333b", "#7fb5b5"),
    ("#472b56", "#c77dbb"),
)

# Status-line verbs that may title-case into the small accent phase label.
_STATUS_VERBS = {
    "downloading": "Downloading",
    "validating": "Validating",
    "updating": "Updating",
    "installing": "Installing",
    "extracting": "Extracting",
    "verifying": "Verifying",
    "checking": "Checking",
    "fetching": "Fetching",
    "processing": "Processing",
}

# Canonical download_status phases plus tolerant aliases for hand-built
# snapshots (demo/tests sometimes say "loading"/"complete"/"cancelled").
_PHASE_ALIASES = {
    "running": download_status.RUNNING,
    "loading": download_status.RUNNING,
    "downloading": download_status.RUNNING,
    "validating": download_status.RUNNING,
    "paused": download_status.PAUSED,
    "pause": download_status.PAUSED,
    "resume": download_status.RUNNING,
    "cancelling": download_status.CANCELLING,
    "canceling": download_status.CANCELLING,
    "cancelled": download_status.CANCELLING,
    "canceled": download_status.CANCELLING,
    "cancel": download_status.CANCELLING,
    "completed": download_status.COMPLETED,
    "complete": download_status.COMPLETED,
    "done": download_status.COMPLETED,
    "success": download_status.COMPLETED,
    "failed": download_status.FAILED,
    "fail": download_status.FAILED,
    "error": download_status.FAILED,
    "idle": download_status.IDLE,
}

_ARROW_GLYPHS = "↓⬇▼⭣"

# Cache-only artwork bounds.  The on-screen tiles are at most 64px, so a
# 256px-longest-side decode (enough for 2x displays) plus a byte cap keeps
# worker memory/CPU tiny even for a corrupt or oversized cache file.  The
# image cache is per-widget (bounded LRU) so widgets never leak decoded
# images into one another, and misses are remembered (also bounded) so a
# large queue of uncached games is not re-stat'ed on every rebuild.
_ARTWORK_MAX_BYTES = 8 * 1024 * 1024
_ARTWORK_MAX_DIMENSION = 256
_ARTWORK_CACHE_LIMIT = 64
_ARTWORK_MISS_LIMIT = 256
_ARTWORK_POOL_THREADS = 2

# Lazily populated by _image_fetcher_class() (or injected by tests).  Kept as
# a module global so the heavy utils.image_fetcher import stays out of this
# standalone widget's import path, matching the lazy imports used by the
# other thumbnail widgets.  Only its cache-only static helpers are used:
# get_from_session_cache() (RAM) and get_cache_path() (a pure path join).
# Nothing here instantiates ImageFetcher, builds a URL, or writes/promotes.
ImageFetcher = None

_artwork_pool: QThreadPool | None = None


def _image_fetcher_class():
    """Return the ImageFetcher class, importing it lazily on first use."""
    global ImageFetcher
    if ImageFetcher is None:
        from utils.image_fetcher import ImageFetcher as imported_fetcher

        ImageFetcher = imported_fetcher
    return ImageFetcher


def _shared_artwork_pool() -> QThreadPool:
    """Process-wide decode pool, created once and never stopped by a widget.

    A dedicated pool (not a per-widget QThread) bounds concurrent decodes
    for large queues, and because widgets never own/stop it, destroying a
    preview while a decode is running cannot tear down a running thread:
    the queued completion simply finds no live receiver and is dropped.
    """
    global _artwork_pool
    if _artwork_pool is None:
        _artwork_pool = QThreadPool()
        _artwork_pool.setMaxThreadCount(_ARTWORK_POOL_THREADS)
    return _artwork_pool


def _canonical_appid(value) -> str | None:
    """Return the canonical decimal AppID string, or None when invalid.

    Strictly a positive integer given as an ``int`` or a decimal string
    (``bool``/floats are refused, as are signed, dotted or path-like
    strings), so a supplied value can never escape the image cache dir
    when handed to ``ImageFetcher.get_cache_path``.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text and text.isascii() and text.isdigit():
            # Canonicalise without int(): stripping leading zeros also
            # avoids Python's huge-int string conversion limit entirely.
            canonical = text.lstrip("0")
            return canonical if canonical and len(canonical) <= 19 else None
    return None


def _cached_artwork_source(appid: str) -> tuple[str, object] | None:
    """Resolve a cache-only source descriptor with no disk/network I/O.

    RAM first (``get_from_session_cache``), then the permanent-cache
    path from ``get_cache_path`` (a pure path join; the file itself is
    only touched by the worker).  Any failure degrades to a miss.
    Shared with the main-window downloads footer, which reuses the same
    bounded worker/caches without building a full preview page.
    """
    try:
        fetcher = _image_fetcher_class()
    except Exception:
        logging.getLogger(__name__).debug("Artwork cache unavailable", exc_info=True)
        return None
    memory_getter = getattr(fetcher, "get_from_session_cache", None)
    if callable(memory_getter):
        try:
            data = memory_getter(appid)
        except Exception:
            data = None
        if isinstance(data, (bytes, bytearray)) and data:
            return ("memory", bytes(data))
    try:
        path = fetcher.get_cache_path(appid)
    except Exception:
        logging.getLogger(__name__).debug("Artwork cache path unavailable", exc_info=True)
        return None
    if path is None:
        return None
    return ("disk", str(path))


class _ArtworkSignals(QObject):
    """Completion channel for one decode job.

    Only plain ``str``/``int`` values travel through the signal (safe for
    queued cross-thread delivery); the decoded ``QImage`` rides along as a
    plain attribute that the GUI receiver reads after the queued signal
    arrives, so no QImage-from-worker-thread marshalling is involved.
    """

    ready = pyqtSignal(str, int)

    def __init__(self) -> None:
        super().__init__()
        self._image: QImage | None = None


def _read_bounded_image(reader: QImageReader) -> QImage | None:
    """Read one image from ``reader``, downscaled before/at decode time."""
    reader.setAutoTransform(True)
    size = reader.size()
    if not size.isValid() or size.width() <= 0 or size.height() <= 0:
        return None
    if max(size.width(), size.height()) > _ARTWORK_MAX_DIMENSION:
        reader.setScaledSize(
            size.scaled(
                _ARTWORK_MAX_DIMENSION,
                _ARTWORK_MAX_DIMENSION,
                Qt.AspectRatioMode.KeepAspectRatio,
            )
        )
    image = reader.read()
    return image if not image.isNull() else None


def _decode_artwork_source(kind: str, source) -> QImage | None:
    """Decode cached artwork on a worker thread.  Reads only; never writes."""
    try:
        if kind == "memory":
            data = bytes(source or b"")
            if not data or len(data) > _ARTWORK_MAX_BYTES:
                return None
            # QBuffer keeps a pointer to the QByteArray (it does not copy),
            # so the array must outlive the reader: keep it in a local for
            # the whole decode instead of passing a temporary.
            array = QByteArray(data)
            buffer = QBuffer(array)
            if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
                return None
            return _read_bounded_image(QImageReader(buffer))
        path = Path(str(source))
        if not path.is_file():
            return None
        size = path.stat().st_size  # OSError propagates to the logged handler below
        if size <= 0 or size > _ARTWORK_MAX_BYTES:
            return None
        return _read_bounded_image(QImageReader(str(path)))
    except Exception:
        logging.getLogger(__name__).debug("Cached artwork decode failed", exc_info=True)
        return None


class _ArtworkDecodeRunnable(QRunnable):
    """One bounded local decode; emits its result when finished."""

    def __init__(self, job_id: int, appid: str, kind: str, source, signals: _ArtworkSignals) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._job_id = int(job_id)
        self._appid = str(appid)
        self._kind = kind
        self._source = source
        self._signals = signals

    def run(self) -> None:  # noqa: N802 - Qt naming
        self._signals._image = _decode_artwork_source(self._kind, self._source)
        self._signals.ready.emit(self._appid, self._job_id)


def _coerce_color(value, fallback: str) -> QColor:
    """Return ``value`` as a QColor, falling back when it is not a colour."""
    try:
        color = QColor(value) if not isinstance(value, QColor) else QColor(value)
    except (TypeError, ValueError):
        color = QColor(fallback)
    return color if color.isValid() else QColor(fallback)


def _blend(color: QColor, other: QColor, amount: float) -> QColor:
    """Blend ``color`` towards ``other`` by ``amount`` (0..1 of other)."""
    amount = max(0.0, min(1.0, float(amount)))
    return QColor(
        round(color.red() + (other.red() - color.red()) * amount),
        round(color.green() + (other.green() - color.green()) * amount),
        round(color.blue() + (other.blue() - color.blue()) * amount),
        round(color.alpha() + (other.alpha() - color.alpha()) * amount),
    )


def _relative_luminance(color: QColor) -> float:
    def channel(value: int) -> float:
        scaled = value / 255.0
        return scaled / 12.92 if scaled <= 0.04045 else ((scaled + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(color.red())
        + 0.7152 * channel(color.green())
        + 0.0722 * channel(color.blue())
    )


def _contrast_ratio(first: QColor, second: QColor) -> float:
    lum_first = _relative_luminance(first)
    lum_second = _relative_luminance(second)
    lighter, darker = max(lum_first, lum_second), min(lum_first, lum_second)
    return (lighter + 0.05) / (darker + 0.05)


def _ensure_contrast(color: QColor, against: QColor, minimum: float) -> QColor:
    """Darken/lighten ``color`` until it contrasts with ``against``.

    The supplied colour is returned unchanged when it already passes, which
    keeps the default pale-blue accent exact on the default charcoal theme.
    """
    result = QColor(color)
    if _contrast_ratio(result, against) >= minimum:
        return result
    target = QColor(0, 0, 0) if _relative_luminance(against) > 0.18 else QColor(255, 255, 255)
    for step in range(1, 41):
        blended = _blend(color, target, step * 0.05)
        if _contrast_ratio(blended, against) >= minimum:
            return blended
        result = blended
    return result


def _css(color: QColor, alpha: float | None = None) -> str:
    """Format a QColor as a stylesheet colour (optionally forcing alpha)."""
    if alpha is None:
        return f"#{color.red():02x}{color.green():02x}{color.blue():02x}"
    alpha = max(0.0, min(1.0, float(alpha)))
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha:.2f})"


def _rgba(color: QColor, alpha: float) -> str:
    return _css(color, alpha)


def _best_text_on(fill: QColor) -> QColor:
    """Pick near-black or white text, whichever reads better on ``fill``."""
    dark_text = QColor("#10141b")
    light_text = QColor("#ffffff")
    if _contrast_ratio(dark_text, fill) >= _contrast_ratio(light_text, fill):
        return dark_text
    return light_text


def _clamp_progress(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None if value is None else int(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        logging.getLogger(__name__).debug("Preview progress unavailable: expected a numeric value")
        return None
    if not math.isfinite(number):
        return None
    return max(0, min(100, int(round(number))))


def _strip_leading_arrow(text: str) -> str:
    cleaned = str(text or "").strip()
    while cleaned and cleaned[0] in _ARROW_GLYPHS:
        cleaned = cleaned[1:].lstrip()
    return cleaned


_SPEED_VALUE_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB)/s$", re.IGNORECASE)
_ETA_VALUE_RE = re.compile(r"^(?:\d+\s*[hms]\s*)+\s*remaining$", re.IGNORECASE)
_CAP_SEGMENT_RE = re.compile(r"\(cap:\s*[^)]*\)")


def parse_download_speed_text(text) -> tuple[str, str, str]:
    """Split one raw speed/status line into ``(speed, eta, activity)``.

    Producers reuse the speed label for phase/file narration
    (``Hashing Replaced_Data/x.pak...``, ``Validating local files...``,
    finished-file events) and placeholders (``ETA: Calculating...``); only
    a measured ``<n> <unit>/s`` value and a numeric ``... remaining`` ETA
    are real metrics.  Cap/region decorations are dropped; every other
    segment is activity for the detail line under the progress bar.
    """
    cleaned = _strip_leading_arrow(str(text or ""))
    if not cleaned:
        return "", "", ""
    segments = [segment.strip() for segment in cleaned.split("|")]
    segments = [segment for segment in segments if segment]
    speed = ""
    eta = ""
    activity_parts: list[str] = []
    for index, segment in enumerate(segments):
        lowered = segment.lower()
        if lowered.startswith("speed:"):
            value = _CAP_SEGMENT_RE.sub("", segment[len("speed:"):]).strip()
            if not speed and _SPEED_VALUE_RE.match(value):
                speed = value
            continue
        if lowered.startswith("eta:"):
            value = segment[len("eta:"):].strip()
            if not eta and _ETA_VALUE_RE.match(value):
                eta = value
            continue
        if index == len(segments) - 1 and ElidedLabel._REGION_TAG_RE.match(segment):
            continue
        value = _CAP_SEGMENT_RE.sub("", segment).strip()
        if not value:
            continue
        if not speed and _SPEED_VALUE_RE.match(value):
            speed = value
            continue
        activity_parts.append(value)
    return speed, eta, " | ".join(activity_parts)


def format_download_speed_text(text, *, stealth: bool = False) -> str:
    """Compact header/footer metrics: real speed · ETA, nothing else."""
    speed, eta, _activity = parse_download_speed_text(text)
    parts = [part for part in (speed, eta) if part]
    if not parts:
        return ""
    formatted = " · ".join(parts)
    return f"[Stealth] {formatted}" if stealth else formatted


class _GradientThumbnail(QWidget):
    """Small artwork tile: real cached art when set, gradient otherwise.

    The active thumbnail tints its gradient fallback from the widget
    accent; queue thumbnails cycle through distinct palettes by row index.
    Two translucent mountain silhouettes and a pale sun disc keep the
    fallback abstract at any size.  Real artwork arrives already decoded
    as a ``QImage`` (off the GUI thread); this widget only makes/caches a
    cover-cropped ``QPixmap`` at paint time, on the GUI thread.
    """

    def __init__(
        self,
        variant: int = 0,
        *,
        active: bool = False,
        accent: QColor | None = None,
        is_light: bool = False,
        radius: float = 10.0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._variant = int(variant)
        self._active = bool(active)
        self._accent = QColor(accent) if accent is not None else None
        self._is_light = bool(is_light)
        self._radius = float(radius)
        self._artwork_image: QImage | None = None
        self._artwork_pixmap: QPixmap | None = None
        self._artwork_pixmap_key = None
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def set_accent(self, accent: QColor) -> None:
        self._accent = QColor(accent)
        self.update()

    def set_artwork_image(self, image: QImage | None) -> None:
        """Show ``image`` (cover-cropped) or fall back to the gradient."""
        self._artwork_image = image if image is not None and not image.isNull() else None
        self._artwork_pixmap = None
        self._artwork_pixmap_key = None
        self.update()

    def has_artwork(self) -> bool:
        return self._artwork_image is not None

    def artwork_image(self) -> QImage | None:
        return self._artwork_image

    def _cover_pixmap(self, width: float, height: float) -> QPixmap | None:
        """GUI-thread cover-crop of the decoded image, cached per size."""
        image = self._artwork_image
        if image is None:
            return None
        dpr = float(self.devicePixelRatioF())
        if not math.isfinite(dpr) or dpr <= 0:
            dpr = 1.0
        target_w = max(1, int(round(max(1.0, width - 1.0) * dpr)))
        target_h = max(1, int(round(max(1.0, height - 1.0) * dpr)))
        key = (target_w, target_h, dpr)
        if self._artwork_pixmap_key == key and self._artwork_pixmap is not None:
            return self._artwork_pixmap

        src_w, src_h = image.width(), image.height()
        if src_w <= 0 or src_h <= 0:
            return None
        target_aspect = target_w / target_h
        src_aspect = src_w / src_h
        if src_aspect > target_aspect:
            crop_w = max(1.0, src_h * target_aspect)
            crop_x = (src_w - crop_w) / 2.0
            crop_rect = QRect(int(round(crop_x)), 0, int(round(crop_w)), src_h)
        else:
            crop_h = max(1.0, src_w / target_aspect)
            crop_y = (src_h - crop_h) / 2.0
            crop_rect = QRect(0, int(round(crop_y)), src_w, int(round(crop_h)))
        # Clamp the rounded crop inside the source (rounding may overshoot).
        crop_rect = crop_rect.intersected(QRect(0, 0, src_w, src_h))
        if crop_rect.width() <= 0 or crop_rect.height() <= 0:
            return None

        cropped = image.copy(crop_rect)
        scaled = cropped.scaled(
            target_w,
            target_h,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pixmap = QPixmap.fromImage(scaled)
        if pixmap.isNull():
            return None
        # Deliberately no devicePixelRatio tag: the pixmap is already sized
        # in device pixels (target * dpr above) and is drawn into the
        # logical target rect, which the painter maps 1:1 in device pixels.
        self._artwork_pixmap = pixmap
        self._artwork_pixmap_key = key
        return pixmap

    def _gradient_colors(self) -> tuple[QColor, QColor]:
        if self._active and self._accent is not None and self._accent.isValid():
            accent = self._accent
            if self._is_light:
                return _blend(accent, QColor(0, 0, 0), 0.35), _blend(accent, QColor(255, 255, 255), 0.25)
            return _blend(accent, QColor(0, 0, 0), 0.45), accent.lighter(112)
        start, end = _THUMB_PALETTES[self._variant % len(_THUMB_PALETTES)]
        return QColor(start), QColor(end)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        rect = self.rect()
        width, height = float(rect.width()), float(rect.height())
        if width <= 0 or height <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        radius = min(self._radius, min(width, height) / 2.0)

        # NOTE: use the QRectF overloads throughout this painter.  The
        # (x, y, w, h) float overloads of drawEllipse/drawRoundedRect crash
        # natively in the PyQt6 build this app ships with when a clip path
        # and antialiasing are active; the QRectF forms are safe.
        bounds = QRectF(0.5, 0.5, width - 1.0, height - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(bounds, radius, radius)
        painter.setClipPath(clip)

        artwork = self._cover_pixmap(width, height)
        if artwork is not None:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            # PyQt6 exposes no 2-arg drawPixmap(QRectF, QPixmap) overload
            # (the C++ default source rect is not bound): the source rect
            # must be passed explicitly or paintEvent raises TypeError.
            painter.drawPixmap(bounds, artwork, QRectF(artwork.rect()))
        else:
            start, end = self._gradient_colors()
            gradient = QLinearGradient(0.0, 0.0, width, height)
            gradient.setColorAt(0.0, start)
            gradient.setColorAt(1.0, end)
            painter.fillRect(rect, gradient)

            shift = (self._variant % 3) * 0.07
            # Pale sun/moon disc, nudged by variant so tiles differ at a glance.
            sun_x = width * (0.70 - shift * 0.4)
            sun_y = height * (0.26 + shift * 0.3)
            sun_r = max(2.0, min(width, height) * 0.10)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 205))
            painter.drawEllipse(QRectF(sun_x - sun_r, sun_y - sun_r, sun_r * 2, sun_r * 2))

            def ridge(points) -> QPolygonF:
                # PyQt6 needs real QPointF objects here; bare (x, y) tuples can
                # produce an invalid polygon that crashes QPainter natively.
                coords = [(x * width, y * height) for x, y in points]
                coords += [(width, height), (0.0, height)]
                return QPolygonF([QPointF(x, y) for x, y in coords])

            if self._variant % 2:
                back = [(0, 0.68), (0.24, 0.40), (0.46, 0.58), (0.70, 0.34), (1, 0.62)]
                front = [(0, 0.88), (0.20, 0.64), (0.42, 0.82), (0.68, 0.60), (1, 0.84)]
            else:
                back = [(0, 0.62), (0.28, 0.36), (0.50, 0.56), (0.74, 0.42), (1, 0.66)]
                front = [(0, 0.84), (0.24, 0.58), (0.48, 0.78), (0.72, 0.56), (1, 0.80)]
            back = [(max(0.0, min(1.0, x + (shift if index % 2 else -shift))) if 0 < index < 4 else x, y)
                    for index, (x, y) in enumerate(back)]

            painter.setBrush(QColor(255, 255, 255, 58))
            painter.drawPolygon(ridge(back))
            painter.setBrush(QColor(8, 12, 20, 104))
            painter.drawPolygon(ridge(front))

        painter.setClipping(False)
        border = QColor(255, 255, 255, 46) if not self._is_light else QColor(10, 16, 24, 36)
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bounds, radius, radius)
        painter.end()


class _PreviewElidedLabel(ElidedLabel):
    """ElidedLabel that stays untruncated until it has actually been shown.

    Qt does not lay out a still-hidden top-level widget's children at their
    real widths (they sit at stale default geometry), so the stock helper
    would elide a title down to a few pixels after ``setText`` but before
    the first show.  Keeping the full text until the first show makes
    set-then-inspect behave intuitively, while every shown/resized state
    elides exactly like :class:`ElidedLabel`.
    """

    def __init__(self, text: str = "", parent=None) -> None:
        self._has_been_shown = False
        super().__init__(text, parent)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._has_been_shown = True
        super().showEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        if not getattr(self, "_has_been_shown", False):
            QLabel.setText(self, self._full_text)
            if self._enable_tooltip:
                self.setToolTip("")
            return
        super()._update_elided()


class _IdleBanner(QWidget):
    """Painted idle panorama: misty ridges, moon and stars, quiet left side.

    A fixed-height, full-width banner drawn with plain ``QPainter`` shapes
    (no assets).  Colours are tinted from the supplied background/accent for
    both themes; a left-side dark gradient keeps the "Ready to download"
    heading and action button legible while the right side stays open sky.
    The star flecks share :class:`StarField` with the title bar: they drift
    and twinkle on a bounded timer that only runs while visible and motion
    is allowed, and only the star sky is repainted per tick (the rest of the
    panorama is cached).  Children are responsible for their own transparent
    backgrounds -- this widget paints its whole rect and never auto-fills.
    """

    def __init__(
        self,
        *,
        background: QColor,
        accent: QColor,
        is_light: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._is_light = bool(is_light)
        background = QColor(background)
        accent = QColor(accent)
        black = QColor(0, 0, 0)
        white = QColor(255, 255, 255)

        def tint(color: QColor, alpha: int) -> QColor:
            return QColor(color.red(), color.green(), color.blue(), alpha)

        if self._is_light:
            self._sky_top = _blend(accent, white, 0.45)
            self._sky_bottom = _blend(accent, white, 0.78)
            self._far = tint(_blend(accent, white, 0.20), 150)
            self._mid = tint(_blend(accent, black, 0.18), 205)
            self._front = tint(_blend(accent, black, 0.48), 242)
            self._left = _blend(accent, black, 0.62)
            self._moon = QColor(255, 255, 255, 235)
            self._mist = QColor(255, 255, 255, 42)
            self._border = QColor(10, 16, 24, 42)
        else:
            self._sky_top = _blend(_blend(background, accent, 0.28), black, 0.18)
            self._sky_bottom = _blend(background, accent, 0.10)
            self._far = tint(_blend(self._sky_bottom, accent, 0.38), 150)
            self._mid = tint(_blend(background, accent, 0.16), 210)
            self._front = tint(_blend(background, black, 0.42), 244)
            self._left = _blend(_blend(background, accent, 0.12), black, 0.35)
            self._moon = QColor(_blend(accent, white, 0.55))
            self._moon.setAlpha(235)
            self._mist = QColor(190, 208, 235, 34)
            self._border = QColor(255, 255, 255, 52)

        self._star_bounds = (0.38, 0.99, 0.04, 0.46)
        self._star_field = StarField(
            count=30,
            seed=23,
            region=self._star_bounds,
            max_radius=1.6,
            band=0.24,
        )
        self._star_elapsed = 0.0
        self._star_color = fleck_color(self._is_light, 150 if self._is_light else 175)
        self._star_timer = QTimer(self)
        self._star_timer.setInterval(60)  # ~16 FPS: smooth drift, cheap paint
        self._star_timer.timeout.connect(self._tick_stars)

        # The moving stars are the only animated part: everything painted
        # after them (trails, moon, ridges, mist, fade, border) is cached as
        # a transparent foreground layer, so a tick costs one blit instead
        # of re-running the whole panorama path.
        self._foreground_cache: QPixmap | None = None
        self._foreground_key = None

        self.setObjectName("idleBanner")
        self.setAccessibleName("Ready to download")
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(0)
        self.setFixedHeight(160)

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
        self._star_elapsed += self._star_timer.interval() / 1000.0
        # Repaint only the sky the stars occupy: the cached foreground and
        # the rest of the banner are left untouched by the raster engine.
        self.update(self._star_region())

    def _star_region(self) -> QRect:
        """Bounding rect of the drifting star field (for partial updates)."""
        width, height = float(self.width()), float(self.height())
        x0, x1, y0, y1 = self._star_bounds
        margin = 20
        return QRect(
            int(x0 * width) - margin,
            int(y0 * height) - margin,
            int((x1 - x0) * width) + margin * 2,
            int((y1 - y0) * height) + margin * 2,
        ).intersected(self.rect())

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._foreground_cache = None
        self._foreground_key = None
        super().resizeEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().showEvent(event)
        self._sync_star_timer()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._star_timer.isActive():
            self._star_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().paintEvent(event)
        rect = self.rect()
        width, height = float(rect.width()), float(rect.height())
        if width <= 0 or height <= 0:
            return

        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # QRectF overloads only (see _GradientThumbnail note on float overloads).
            bounds = QRectF(0.5, 0.5, width - 1.0, height - 1.0)
            clip = QPainterPath()
            clip.addRoundedRect(bounds, 16.0, 16.0)
            painter.setClipPath(clip)

            sky = QLinearGradient(0.0, 0.0, 0.0, height)
            sky.setColorAt(0.0, self._sky_top)
            sky.setColorAt(1.0, self._sky_bottom)
            painter.fillRect(rect, sky)

            painter.setPen(Qt.PenStyle.NoPen)
            # Shared deterministic Milky Way over the open right-hand sky only,
            # so the left text area stays quiet; the host timer advances elapsed.
            self._star_field.draw(
                painter,
                width,
                height,
                color=self._star_color,
                elapsed=self._star_elapsed,
            )

            # Everything painted after the stars is static: blit its cached
            # layer instead of rebuilding the panorama on every animation tick.
            foreground = self._foreground_pixmap(width, height)
            if foreground is not None:
                painter.drawPixmap(0, 0, foreground)
        finally:
            painter.end()

    def _foreground_pixmap(self, width: float, height: float) -> QPixmap | None:
        """Cached post-star panorama for the current size and pixel ratio."""
        dpr = float(self.devicePixelRatioF())
        if not math.isfinite(dpr) or dpr <= 0:
            dpr = 1.0
        key = (int(round(width)), int(round(height)), round(dpr, 3))
        if self._foreground_key == key and self._foreground_cache is not None:
            return self._foreground_cache
        pixmap = QPixmap(
            max(1, int(round(width * dpr))), max(1, int(round(height * dpr)))
        )
        pixmap.fill(Qt.GlobalColor.transparent)
        pixmap.setDevicePixelRatio(dpr)
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            self._paint_foreground(painter, width, height)
        finally:
            painter.end()
        if pixmap.isNull():
            return None
        self._foreground_cache = pixmap
        self._foreground_key = key
        return pixmap

    def _paint_foreground(self, painter: QPainter, width: float, height: float) -> None:
        """Trails, moon, ridges, mist, left fade and border (all static)."""
        bounds = QRectF(0.5, 0.5, width - 1.0, height - 1.0)
        clip = QPainterPath()
        clip.addRoundedRect(bounds, 16.0, 16.0)
        painter.setClipPath(clip)

        # Sky trails arcing across the upper right.
        for x1, y1, x2, y2, alpha in (
            (0.58, 0.30, 0.78, 0.13, 110),
            (0.66, 0.36, 0.88, 0.20, 80),
            (0.52, 0.22, 0.66, 0.10, 70),
        ):
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(255, 255, 255, alpha), 1.4))
            painter.drawLine(QPointF(x1 * width, y1 * height), QPointF(x2 * width, y2 * height))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, alpha + 70))
            painter.drawEllipse(QRectF(x2 * width - 2.0, y2 * height - 2.0, 4.0, 4.0))

        # Moon with a soft layered halo, high on the right.
        moon_x, moon_y = width * 0.84, height * 0.30
        moon_r = max(7.0, min(width, height) * 0.13)
        for scale, alpha in ((2.4, 16), (1.7, 26)):
            glow_r = moon_r * scale
            painter.setBrush(QColor(255, 255, 255, alpha))
            painter.drawEllipse(
                QRectF(moon_x - glow_r, moon_y - glow_r, glow_r * 2, glow_r * 2)
            )
        painter.setBrush(self._moon)
        painter.drawEllipse(QRectF(moon_x - moon_r, moon_y - moon_r, moon_r * 2, moon_r * 2))
        painter.setBrush(QColor(self._left.red(), self._left.green(), self._left.blue(), 36))
        for crater_x, crater_y, crater_r in ((0.30, 0.82, 0.16), (0.62, 0.62, 0.11), (0.78, 0.30, 0.09)):
            painter.drawEllipse(
                QRectF(
                    moon_x + (crater_x - 0.30) * moon_r * 2 - crater_r * moon_r,
                    moon_y + (crater_y - 0.62) * moon_r * 2 - crater_r * moon_r,
                    crater_r * moon_r * 2,
                    crater_r * moon_r * 2,
                )
            )

        def ridge(points, color: QColor) -> None:
            coords = [(x * width, y * height) for x, y in points]
            coords += [(width, height), (0.0, height)]
            painter.setBrush(color)
            painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in coords]))

        ridge(
            [(0, 0.62), (0.14, 0.46), (0.30, 0.58), (0.46, 0.38), (0.64, 0.54), (0.82, 0.42), (1, 0.58)],
            self._far,
        )
        ridge(
            [(0, 0.74), (0.18, 0.54), (0.36, 0.68), (0.54, 0.48), (0.74, 0.64), (0.90, 0.52), (1, 0.70)],
            self._mid,
        )
        ridge(
            [(0, 0.88), (0.16, 0.70), (0.34, 0.82), (0.52, 0.64), (0.72, 0.80), (0.88, 0.68), (1, 0.84)],
            self._front,
        )

        # Mist bands drifting over the lower ridges.
        painter.setBrush(self._mist)
        painter.drawEllipse(QRectF(width * 0.28, height * 0.54, width * 0.78, height * 0.20))
        painter.setBrush(QColor(255, 255, 255, 20 if not self._is_light else 26))
        painter.drawEllipse(QRectF(width * 0.52, height * 0.66, width * 0.56, height * 0.16))

        # Darker, quiet left area behind the heading/buttons, fading out
        # before the moonlit right-hand sky.  Painted over the ridges (not
        # auto-filled), so no opaque child rectangle shows through.
        left_fade = QLinearGradient(0.0, 0.0, width * 0.70, 0.0)
        left = self._left
        left_fade.setColorAt(0.0, QColor(left.red(), left.green(), left.blue(), 232))
        left_fade.setColorAt(0.55, QColor(left.red(), left.green(), left.blue(), 165))
        left_fade.setColorAt(1.0, QColor(left.red(), left.green(), left.blue(), 0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.fillRect(self.rect(), left_fade)

        painter.setClipping(False)
        painter.setPen(QPen(self._border, 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(bounds, 16.0, 16.0)


class DownloadsPreview(QWidget):
    """Balanced Downloads preview: active download card plus the queue.

    Feed it with :meth:`set_active` / :meth:`set_queue` for identity and
    queue rows, and :meth:`render` with ``DownloadStatusState`` snapshots for
    phase/progress/speed/control visibility.  Pressing the buttons emits the
    matching no-arg signal; nothing else happens inside the widget.
    """

    pause_requested = pyqtSignal()
    cancel_requested = pyqtSignal()
    settings_requested = pyqtSignal()

    def __init__(self, parent=None, *, background: str = "#111318", accent: str = "#a1c9fd") -> None:
        super().__init__(parent)

        # -- theme derivation (respects light backgrounds) -----------------
        self._background_color = _coerce_color(background, "#111318")
        self._accent_color = _coerce_color(accent, "#a1c9fd")
        self._is_light = self._background_color.lightness() > 128

        white = QColor(255, 255, 255)
        black = QColor(0, 0, 0)
        if self._is_light:
            self._card_color = _blend(self._background_color, white, 0.55)
            self._text_color = QColor("#172231")
            overlay_rgb = QColor(23, 34, 49)
        else:
            self._card_color = _blend(self._background_color, white, 0.07)
            self._text_color = QColor("#f3f6fb")
            overlay_rgb = QColor(243, 246, 251)
        self._overlay_rgb = overlay_rgb

        # Accent used for small text must stay legible on the card; the fill
        # additionally needs to carry button text on light themes.
        self._accent_ink = _ensure_contrast(self._accent_color, self._card_color, 4.5)
        fill_minimum = 4.5 if self._is_light else 3.0
        self._accent_fill = _ensure_contrast(self._accent_color, self._card_color, fill_minimum)
        danger_base = QColor("#d64541")
        self._danger_ink = _ensure_contrast(danger_base, self._card_color, 4.5)
        self._danger_fill = _ensure_contrast(danger_base, self._card_color, fill_minimum)
        self._on_accent = _best_text_on(self._accent_fill)

        # Idle banner: its left side is darkened in both themes, so banner
        # text is always light ink contrast-checked against that left tint.
        if self._is_light:
            self._banner_left_color = _blend(self._accent_color, black, 0.62)
        else:
            self._banner_left_color = _blend(_blend(self._background_color, self._accent_color, 0.12), black, 0.35)
        self._banner_text_color = _ensure_contrast(white, self._banner_left_color, 4.5)
        self._banner_text_css = _css(self._banner_text_color)

        self._text_css = _css(self._text_color)
        self._muted_css = _rgba(overlay_rgb, 0.68 if self._is_light else 0.66)
        self._faint_css = _rgba(overlay_rgb, 0.62 if self._is_light else 0.60)
        self._accent_ink_css = _css(self._accent_ink)
        self._danger_ink_css = _css(self._danger_ink)
        border_alpha = 0.15 if self._is_light else 0.14
        self._border_css = _rgba(overlay_rgb, border_alpha)
        self._track_css = _rgba(overlay_rgb, 0.16 if not self._is_light else 0.15)

        # -- presentation state (fed by set_active/render) ------------------
        self._active_name = ""
        self._derived_name = ""
        self._active_subtitle = ""
        self._active_detail = ""
        self._explicit_active = False
        self._rendered_phase: str | None = None
        self._phase_verb = "Downloading"
        self._last_controls_visible = False
        self._last_pause_label = "Pause"
        self._progress_value: int | None = None
        self._progress_visible = False
        self._speed_text = ""
        self._current_stats = None
        self._activity_text = ""
        self._speed_stealth = False
        self._queue_rows: list[tuple[str, str]] = []
        self._queue_appids: list[str | None] = []
        self._queue_thumbnails: list[_GradientThumbnail] = []
        self.queue_row_widgets: list[QWidget] = []
        # Idle-banner actions stay hidden for standalone previews until the
        # hosting surface opts in (see set_idle_actions_enabled).
        self._idle_actions_enabled = False
        self._idle_shown = False

        # -- cached-artwork state (cache-only; see module docstring) --------
        self._artwork_pool = _shared_artwork_pool()
        self._active_appid: str | None = None
        self._artwork_cache: OrderedDict[str, QImage] = OrderedDict()
        self._artwork_misses: OrderedDict[str, bool] = OrderedDict()
        self._artwork_jobs: dict[int, _ArtworkSignals] = {}
        self._artwork_inflight: dict[str, int] = {}
        self._artwork_job_seq = 0

        self.setObjectName("downloadsPreview")
        self.setAccessibleName("Downloads preview")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        palette = self.palette()
        palette.setColor(palette.ColorRole.Window, self._background_color)
        palette.setColor(palette.ColorRole.WindowText, self._text_color)
        self.setPalette(palette)
        self.setAutoFillBackground(True)
        self.setStyleSheet(
            f"DownloadsPreview {{ background-color: {_css(self._background_color)}; color: {self._text_css}; }}"
        )

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(18, 16, 18, 16)
        root_layout.setSpacing(12)

        # -- header: title left, accent speed right -------------------------
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(8)

        self.heading_label = QLabel("Downloads", self)
        self.heading_label.setObjectName("downloadsHeading")
        self.heading_label.setAccessibleName("Downloads")
        self.heading_label.setStyleSheet(
            f"color: {self._text_css}; font-size: 20px; font-weight: 700;"
            " background: transparent; border: none;"
        )
        self.heading_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        header_layout.addWidget(self.heading_label)
        header_layout.addStretch(1)

        self.speed_arrow_label = QLabel("↓", self)
        self.speed_arrow_label.setObjectName("speedArrow")
        self.speed_arrow_label.setStyleSheet(
            f"color: {self._accent_ink_css}; font-size: 13px; font-weight: 700;"
            " background: transparent; border: none;"
        )
        self.speed_arrow_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        # Stats row (NETWORK / PEAK / DISK): speed_label is the NETWORK
        # value so the legacy string-only route renders in the same slot
        # (PEAK/DISK show "—" when no structured stats are present).
        self._stats_row = QWidget(self)
        _stats_layout = QHBoxLayout(self._stats_row)
        _stats_layout.setContentsMargins(0, 0, 0, 0)
        _stats_layout.setSpacing(14)
        _stats_layout.addWidget(self.speed_arrow_label)

        def _stat_block(caption, object_name, accessible):
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(0)
            cap = QLabel(caption, self._stats_row)
            cap.setStyleSheet(
                f"color: {self._muted_css}; font-size: 8px; font-weight: 700;"
                " background: transparent; border: none;"
            )
            col.addWidget(cap)
            val = _PreviewElidedLabel("—", self._stats_row)
            val.setObjectName(object_name)
            val.setAccessibleName(accessible)
            val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val.setStyleSheet(
                f"color: {self._accent_ink_css}; font-size: 12px; font-weight: 600;"
                " background: transparent; border: none;"
            )
            val.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            col.addWidget(val)
            wrap = QWidget(self._stats_row)
            wrap.setLayout(col)
            _stats_layout.addWidget(wrap)
            return val

        self.speed_label = _stat_block("▂▄▆ NETWORK", "downloadSpeed", "Download speed")
        self.peak_label = _stat_block("▲ PEAK", "downloadPeak", "Peak download speed")
        self.disk_label = _stat_block("⬇ DISK", "downloadDisk", "Disk write speed")
        header_layout.addWidget(self._stats_row)
        root_layout.addLayout(header_layout)

        # -- idle banner (replaces the plain empty-active placeholder) -------
        # ``empty_label`` is the banner's "Ready to download" heading: it
        # stays the visible idle label tests/hosts look for, and no second
        # empty-state line repeats it above the queue.  The action buttons
        # live inside the banner but stay hidden until the host opts in.
        self.idle_banner = _IdleBanner(
            background=self._background_color,
            accent=self._accent_color,
            is_light=self._is_light,
            parent=self,
        )
        banner_layout = QVBoxLayout(self.idle_banner)
        banner_layout.setContentsMargins(22, 18, 22, 18)
        banner_layout.setSpacing(12)
        banner_layout.addStretch(1)

        self.empty_label = _PreviewElidedLabel("Ready to download", self.idle_banner)
        self.empty_label.setObjectName("activeEmpty")
        self.empty_label.setAccessibleName("Ready to download")
        self.empty_label.setStyleSheet(
            f"color: {self._banner_text_css}; font-size: 23px; font-weight: 800;"
            " background: transparent; border: none;"
        )
        self.empty_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        banner_layout.addWidget(self.empty_label)

        idle_buttons_row = QHBoxLayout()
        idle_buttons_row.setContentsMargins(0, 0, 0, 0)
        idle_buttons_row.setSpacing(8)

        self.settings_button = QPushButton("Download settings", self.idle_banner)
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setAccessibleName("Download settings")
        self.settings_button.setToolTip("Download settings")
        self.settings_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.settings_button.setAutoDefault(False)
        self.settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_button.setStyleSheet(self._settings_button_style())
        self.settings_button.setVisible(False)
        idle_buttons_row.addWidget(self.settings_button)
        idle_buttons_row.addStretch(1)
        banner_layout.addLayout(idle_buttons_row)
        banner_layout.addStretch(1)
        root_layout.addWidget(self.idle_banner)

        # -- active card -----------------------------------------------------
        self.active_card = QFrame(self)
        self.active_card.setObjectName("activeDownloadCard")
        self.active_card.setStyleSheet(
            "QFrame#activeDownloadCard {"
            f" background-color: {_css(self._card_color)};"
            f" border: 1px solid {self._border_css};"
            " border-radius: 14px;"
            "}"
        )
        shadow = QGraphicsDropShadowEffect(self.active_card)
        shadow.setBlurRadius(16.0)
        shadow.setOffset(0.0, 2.0)
        shadow.setColor(QColor(0, 0, 0, 55 if not self._is_light else 38))
        self.active_card.setGraphicsEffect(shadow)

        card_layout = QVBoxLayout(self.active_card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(12)

        self.active_thumbnail = _GradientThumbnail(
            0,
            active=True,
            accent=self._accent_color,
            is_light=self._is_light,
            radius=12.0,
            parent=self.active_card,
        )
        self.active_thumbnail.setObjectName("activeThumbnail")
        self.active_thumbnail.setAccessibleName("Abstract artwork")
        self.active_thumbnail.setFixedSize(64, 64)
        top_row.addWidget(self.active_thumbnail)

        text_column = QVBoxLayout()
        text_column.setContentsMargins(0, 0, 0, 0)
        text_column.setSpacing(2)

        self.phase_label = QLabel("Downloading", self.active_card)
        self.phase_label.setObjectName("activePhase")
        self.phase_label.setAccessibleName("Download phase")
        text_column.addWidget(self.phase_label)

        self.title_label = _PreviewElidedLabel("", self.active_card)
        self.title_label.setObjectName("activeTitle")
        self.title_label.setStyleSheet(
            f"color: {self._text_css}; font-size: 15px; font-weight: 700;"
            " background: transparent; border: none;"
        )
        text_column.addWidget(self.title_label)

        self.subtitle_label = _PreviewElidedLabel("", self.active_card)
        self.subtitle_label.setObjectName("activeSubtitle")
        self.subtitle_label.setStyleSheet(
            f"color: {self._muted_css}; font-size: 12px; background: transparent; border: none;"
        )
        text_column.addWidget(self.subtitle_label)
        top_row.addLayout(text_column, 1)
        card_layout.addLayout(top_row)

        self.progress_bar = QProgressBar(self.active_card)
        self.progress_bar.setObjectName("downloadProgress")
        self.progress_bar.setAccessibleName("Download progress")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._apply_progress_style(failed=False)
        card_layout.addWidget(self.progress_bar)

        # Wire-bytes row (structured stats only; hidden on the legacy route).
        self.wire_label = _PreviewElidedLabel("", self.active_card)
        self.wire_label.setObjectName("downloadWire")
        self.wire_label.setAccessibleName("Downloaded network data")
        self.wire_label.setStyleSheet(
            f"color: {self._muted_css}; font-size: 11px; background: transparent; border: none;"
        )
        self.wire_label.setVisible(False)
        card_layout.addWidget(self.wire_label)

        self.wire_bar = QProgressBar(self.active_card)
        self.wire_bar.setObjectName("downloadWireProgress")
        self.wire_bar.setAccessibleName("Network data downloaded")
        self.wire_bar.setTextVisible(False)
        self.wire_bar.setRange(0, 1000)
        self.wire_bar.setValue(0)
        self.wire_bar.setFixedHeight(4)
        self.wire_bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.wire_bar.setStyleSheet(
            "QProgressBar {"
            f" background-color: {self._track_css};"
            " border: none; border-radius: 2px; min-height: 4px; max-height: 4px;"
            "}"
            f"QProgressBar::chunk {{ background-color: {_css(self._accent_fill)}; border-radius: 2px; }}"
        )
        self.wire_bar.setVisible(False)
        card_layout.addWidget(self.wire_bar)

        detail_row = QHBoxLayout()
        detail_row.setContentsMargins(0, 0, 0, 0)
        detail_row.setSpacing(8)

        self.detail_label = _PreviewElidedLabel("", self.active_card)
        self.detail_label.setObjectName("downloadDetail")
        self.detail_label.setStyleSheet(
            f"color: {self._muted_css}; font-size: 12px; background: transparent; border: none;"
        )
        detail_row.addWidget(self.detail_label, 1)

        self.percent_label = QLabel("", self.active_card)
        self.percent_label.setObjectName("downloadPercent")
        self.percent_label.setAccessibleName("Download percent complete")
        self.percent_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.percent_label.setStyleSheet(
            f"color: {self._text_css}; font-size: 12px; font-weight: 700;"
            " background: transparent; border: none;"
        )
        detail_row.addWidget(self.percent_label)
        card_layout.addLayout(detail_row)

        buttons_row = QHBoxLayout()
        buttons_row.setContentsMargins(0, 0, 0, 0)
        buttons_row.setSpacing(8)

        self.pause_button = QPushButton("Pause", self.active_card)
        self.pause_button.setObjectName("pauseButton")
        self.pause_button.setAccessibleName("Pause download")
        self.pause_button.setToolTip("Pause download")
        self.pause_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.pause_button.setAutoDefault(False)
        self.pause_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_button.setStyleSheet(self._primary_button_style())
        buttons_row.addWidget(self.pause_button)

        self.cancel_button = QPushButton("Cancel", self.active_card)
        self.cancel_button.setObjectName("cancelButton")
        self.cancel_button.setAccessibleName("Cancel download")
        self.cancel_button.setToolTip("Cancel download")
        self.cancel_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.cancel_button.setAutoDefault(False)
        self.cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_button.setStyleSheet(self._secondary_button_style())
        buttons_row.addWidget(self.cancel_button)
        buttons_row.addStretch(1)
        card_layout.addLayout(buttons_row)
        root_layout.addWidget(self.active_card)

        # -- queue -----------------------------------------------------------
        queue_header = QHBoxLayout()
        queue_header.setContentsMargins(0, 0, 0, 0)
        queue_header.setSpacing(8)

        self.queue_heading_label = QLabel("Up next", self)
        self.queue_heading_label.setObjectName("upNextHeading")
        self.queue_heading_label.setAccessibleName("Up next")
        self.queue_heading_label.setStyleSheet(
            f"color: {self._text_css}; font-size: 13px; font-weight: 700;"
            " background: transparent; border: none;"
        )
        queue_header.addWidget(self.queue_heading_label)

        self.queue_count_label = QLabel("(0)", self)
        self.queue_count_label.setObjectName("queueCount")
        self.queue_count_label.setAccessibleName("0 queued downloads")
        self.queue_count_label.setStyleSheet(
            f"color: {self._muted_css}; font-size: 11px; font-weight: 600;"
            f" background-color: {_rgba(overlay_rgb, 0.09 if not self._is_light else 0.07)};"
            " border: none; border-radius: 9px; padding: 2px 8px;"
        )
        queue_header.addWidget(self.queue_count_label)
        queue_header.addStretch(1)
        root_layout.addLayout(queue_header)

        self.queue_container = QWidget(self)
        self.queue_container.setObjectName("queueList")
        self.queue_layout = QVBoxLayout(self.queue_container)
        self.queue_layout.setContentsMargins(0, 0, 0, 0)
        self.queue_layout.setSpacing(6)
        root_layout.addWidget(self.queue_container)

        self.queue_empty_label = _PreviewElidedLabel("No downloads queued", self)
        self.queue_empty_label.setObjectName("queueEmpty")
        self.queue_empty_label.setAccessibleName("No downloads queued")
        self.queue_empty_label.setStyleSheet(
            f"color: {self._muted_css}; font-size: 12px; background: transparent; border: none;"
        )
        root_layout.addWidget(self.queue_empty_label)

        root_layout.addStretch(1)

        # Friendly aliases for the well-known child widgets.
        self.downloads_heading_label = self.heading_label
        self.speed_arrow = self.speed_arrow_label
        self.active_empty_label = self.empty_label
        self.ready_label = self.empty_label
        self.idle_ready_label = self.empty_label
        self.active_phase_label = self.phase_label
        self.name_label = self.title_label
        self.active_title_label = self.title_label
        self.active_subtitle_label = self.subtitle_label
        self.download_progress_bar = self.progress_bar
        self.active_detail_label = self.detail_label
        self.progress_percent_label = self.percent_label
        self.up_next_label = self.queue_heading_label
        self.queue_title_label = self.queue_heading_label

        self.pause_button.clicked.connect(lambda _checked=False: self.pause_requested.emit())
        self.cancel_button.clicked.connect(lambda _checked=False: self.cancel_requested.emit())
        self.settings_button.clicked.connect(lambda _checked=False: self.settings_requested.emit())

        self._refresh_phase_style(failed=False)
        self._refresh_active_texts(download_status.RUNNING)
        self._show_active_card(False)
        self._apply_control_state()
        self._set_speed_visible(False)
        # A sensible standalone size; also lays the labels out at full width
        # so elided text starts from the untruncated string before first show.
        # Layouts/parents are free to resize this at any time.
        self.resize(680, 520)

    # -- public API -----------------------------------------------------------

    def set_idle_actions_enabled(self, enabled: bool) -> None:
        """Show/hide the idle banner's Download settings action.

        Standalone previews keep it hidden (the default); the hosting
        DownloadsSurface opts in.  The button only ever appears while the
        idle banner itself is shown -- enabling while a download is active
        takes effect on the next return to idle.
        """
        self._idle_actions_enabled = bool(enabled)
        self._refresh_idle_actions()

    def set_active(
        self, name: str, subtitle: str = "", detail: str = "", *, appid=None
    ) -> None:
        """Present the active download identified by ``name``.

        ``subtitle`` (e.g. ``"Update · 4 min left"``) and ``detail`` (e.g.
        ``"5.04 GB of 8 GB"``) are shown muted under/next to the progress.
        ``appid`` (keyword-only) optionally selects cached artwork: a
        strictly positive numeric AppID shows its cached thumbnail once
        decoded, while ``None``/an invalid value keeps the gradient
        fallback (and clears any previous game's art, so one game never
        shows another's thumbnail).  Repeating the same AppID on progress
        ticks -- the usual ``render(state)`` then ``set_active(...)``
        pattern -- performs no new lookup, decode or I/O.

        Once any state has been rendered, this only updates the text and
        honours the phase/controls visibility from the last render (so the
        host pattern ``render(state)`` then ``set_active(...)`` per tick
        keeps a completed/cancelling/paused presentation intact).  Before
        the first render -- or after an idle reset -- it presents a live
        download with enabled Pause/Cancel.
        """
        name_text = str(name or "").strip()
        if name_text:
            self._active_name = name_text
            self._explicit_active = True
        self._active_subtitle = str(subtitle or "")
        self._active_detail = str(detail or "")
        self._sync_active_artwork(appid)

        if self._rendered_phase in (None, download_status.IDLE):
            self._rendered_phase = download_status.RUNNING
            self._phase_verb = "Downloading"
            self._last_controls_visible = True
            self._last_pause_label = "Pause"

        if self._active_name:
            self.active_thumbnail.setAccessibleName(f"Artwork for {self._active_name}")
        self._show_active_card(True)
        self._refresh_active_texts(self._rendered_phase)
        self._apply_control_state()

    def set_queue(self, rows) -> None:
        """Replace the "Up next" rows with ``(name, action)`` pairs.

        Each row may also be a ``(name, action, appid)`` triple; a ``None``
        (or invalid) AppID simply keeps that row's gradient thumbnail.
        Existing pairs keep working unchanged.  Rows are numbered from 1
        and keep the given order.  This is the only method that rebuilds
        queue widgets; ``render()`` never touches them.  Decodes are
        deduplicated by AppID (active card and duplicate rows share one),
        applied from the per-widget cache when already decoded, and a
        completion is only ever applied to rows that still carry its
        AppID -- never to whatever game now sits at the old row index.
        """
        normalized: list[tuple[str, str]] = []
        normalized_appids: list[str | None] = []
        for row in rows or []:
            if row is None:
                continue
            appid_value = None
            if isinstance(row, str):
                name, action = row, ""
            else:
                try:
                    name, action = row
                except (TypeError, ValueError):
                    try:
                        name = row[0]
                        action = row[1] if len(row) > 1 else ""
                        appid_value = row[2] if len(row) > 2 else None
                    except (TypeError, IndexError, KeyError):
                        logging.getLogger(__name__).debug("Skipping invalid preview queue row")
                        continue
            normalized.append((str(name or "").strip(), str(action or "").strip()))
            normalized_appids.append(_canonical_appid(appid_value))
        self._queue_rows = normalized
        self._queue_appids = normalized_appids

        while self.queue_layout.count():
            item = self.queue_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        self.queue_row_widgets = []
        self._queue_thumbnails = []
        row_background = _rgba(self._overlay_rgb, 0.045 if not self._is_light else 0.04)
        for index, ((name, action), _row_appid) in enumerate(zip(normalized, normalized_appids)):
            row_widget = QFrame(self.queue_container)
            row_widget.setObjectName("queueRow")
            row_widget.setAccessibleName(f"{name}, {action}" if action else name)
            row_widget.setStyleSheet(
                "QFrame#queueRow {"
                f" background-color: {row_background};"
                " border: 1px solid transparent; border-radius: 10px;"
                "}"
            )
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(10, 6, 12, 6)
            row_layout.setSpacing(10)

            number_label = QLabel(str(index + 1), row_widget)
            number_label.setObjectName("queueNumber")
            number_label.setAccessibleName(f"Queue position {index + 1}")
            number_label.setFixedWidth(20)
            number_label.setAlignment(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter)
            number_label.setStyleSheet(
                f"color: {self._faint_css}; font-size: 11px; font-weight: 600;"
                " background: transparent; border: none;"
            )
            row_layout.addWidget(number_label)

            thumbnail = _GradientThumbnail(
                index,
                is_light=self._is_light,
                radius=9.0,
                parent=row_widget,
            )
            thumbnail.setObjectName("queueThumbnail")
            thumbnail.setAccessibleName(f"Artwork for {name}" if name else "Abstract artwork")
            thumbnail.setFixedSize(38, 38)
            row_layout.addWidget(thumbnail)
            self._queue_thumbnails.append(thumbnail)

            name_label = _PreviewElidedLabel(name, row_widget)
            name_label.setObjectName("queueName")
            name_label.setAccessibleName(name)
            name_label.setStyleSheet(
                f"color: {self._text_css}; font-size: 12px; font-weight: 600;"
                " background: transparent; border: none;"
            )
            row_layout.addWidget(name_label, 1)

            action_label = _PreviewElidedLabel(action, row_widget)
            action_label.setObjectName("queueAction")
            action_label.setAccessibleName(action)
            action_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            action_label.setStyleSheet(
                f"color: {self._faint_css}; font-size: 11px; background: transparent; border: none;"
            )
            # Preferred policy + a text-based minimum width: without it the
            # neighbouring name (stretch + Ignored policy) starves the action
            # to zero width.  The name elides first on narrow widths instead.
            action_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            if action:
                action_width = action_label.fontMetrics().horizontalAdvance(action) + 6
                action_label.setMinimumWidth(action_width)
            action_label.setVisible(bool(action))
            row_layout.addWidget(action_label)

            self.queue_layout.addWidget(row_widget)
            self.queue_row_widgets.append(row_widget)

        # Artwork second pass, once every current row/thumbnail is final:
        # cached images apply immediately (no I/O); anything else starts
        # at most one decode per AppID, shared with the active card and
        # with duplicate queue rows.
        for queued_appid, queued_thumbnail in zip(self._queue_appids, self._queue_thumbnails):
            if queued_appid is None:
                continue
            cached = self._cached_artwork_image(queued_appid)
            if cached is not None:
                queued_thumbnail.set_artwork_image(cached)
            else:
                self._request_artwork(queued_appid)

        count = len(normalized)
        self.queue_count_label.setText(f"({count})")
        self.queue_count_label.setAccessibleName(
            f"{count} queued download" if count == 1 else f"{count} queued downloads"
        )
        self.queue_empty_label.setVisible(count == 0)

    def render(
        self, state: download_status.DownloadStatusState, *, stealth: bool = False
    ) -> None:
        """Paint one immutable ``DownloadStatusState`` snapshot.

        Honours ``controls_visible``/``progress_visible``/``speed_visible``
        and the phase: running/paused show enabled controls (Pause -> Resume
        while paused), cancelling shows them disabled, and completed/failed
        hide them.  An explicit name/subtitle/detail from :meth:`set_active`
        is never overwritten by the status line.  ``stealth`` (live proxied
        job only, decided by the host) prefixes the header speed; phase/file
        narration parsed from the raw speed line shows under the progress
        bar when no explicit detail was set.
        """
        if state is None:
            state = download_status.DownloadStatusState()

        phase = self._normalize_phase(getattr(state, "phase", download_status.IDLE))
        self._rendered_phase = phase

        status_text = str(getattr(state, "status_text", "") or "").strip()
        verb, candidate = self._parse_status_text(status_text)
        if verb:
            self._phase_verb = verb
        if candidate and not self._explicit_active:
            if candidate.lower() not in _STATUS_VERBS and candidate.lower() != phase:
                self._derived_name = candidate

        # Progress (indeterminate while the value is still unknown).
        progress_value = _clamp_progress(getattr(state, "progress", None))
        if phase == download_status.COMPLETED and progress_value is None:
            progress_value = 100
        self._progress_value = progress_value
        self._progress_visible = bool(
            getattr(
                state,
                "progress_visible",
                progress_value is not None
                or phase in (download_status.RUNNING, download_status.PAUSED, download_status.CANCELLING),
            )
        )
        if progress_value is None:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setValue(0)
            self.progress_bar.setAccessibleDescription("Indeterminate download progress")
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(progress_value)
            self.progress_bar.setAccessibleDescription(f"{progress_value}% complete")
        self.progress_bar.setVisible(self._progress_visible)
        self._apply_progress_style(failed=phase == download_status.FAILED)

        # Header metrics: only a measured speed / numeric ETA while running
        # (never stale text on paused/terminal snapshots); narration parsed
        # from the same raw line is kept as activity for under the bar.
        raw_speed_text = str(getattr(state, "speed_text", "") or "")
        activity_text = parse_download_speed_text(raw_speed_text)[2]
        self._activity_text = (
            activity_text
            if phase
            in (
                download_status.RUNNING,
                download_status.PAUSED,
                download_status.CANCELLING,
            )
            else ""
        )
        self._speed_stealth = bool(stealth) and phase == download_status.RUNNING
        # Same shared formatter as the footer (one speed · ETA format).
        speed_text = format_download_speed_text(
            raw_speed_text, stealth=self._speed_stealth
        )
        speed_requested = bool(getattr(state, "speed_visible", bool(speed_text)))
        _stats = getattr(state, "stats", None)
        self._current_stats = _stats if isinstance(_stats, dict) else None
        if self._current_stats is not None:
            def _rate(key):
                try:
                    bps = int(self._current_stats.get(key) or 0)
                except (TypeError, ValueError):
                    bps = 0
                return f"{format_size(bps)}/s" if bps > 0 else "—"

            network_text = _rate("network_bps")
            peak_text = _rate("peak_bps")
            disk_text = _rate("disk_bps")
            show_speed = phase == download_status.RUNNING and (
                speed_requested
                or bool(speed_text)
                or network_text != "—"
                or peak_text != "—"
                or disk_text != "—"
            )
        else:
            network_text = speed_text
            peak_text = disk_text = "—"
            show_speed = (
                speed_requested
                and bool(speed_text)
                and phase == download_status.RUNNING
            )
        if phase != download_status.RUNNING:
            # Never leave stale metrics parked in the hidden header label.
            speed_text = ""
            network_text = ""
            peak_text = disk_text = "—"
        self._speed_text = speed_text
        self.speed_label.setText(network_text)
        self.peak_label.setText(peak_text)
        self.disk_label.setText(disk_text)
        self.speed_label.setToolTip(f"↓ {network_text}" if show_speed else "")
        self._set_speed_visible(show_speed)

        # Controls: label, visibility and enabled state follow the phase.
        pause_label = str(getattr(state, "pause_label", "") or "").strip()
        if phase == download_status.PAUSED:
            pause_label = "Resume"
        elif not pause_label:
            pause_label = "Pause"
        self._last_pause_label = pause_label
        self._last_controls_visible = bool(
            getattr(state, "controls_visible", phase in (download_status.RUNNING, download_status.PAUSED))
        )

        self._show_active_card(phase != download_status.IDLE)
        self._refresh_active_texts(phase)
        self._apply_control_state()

    # -- cached artwork (cache-only, decoded off the GUI thread) -------------
    #
    # Invariants: every thumbnail always displays either *its own* game's
    # cached image or the gradient fallback -- never another game's art.
    # A completion is applied by AppID against the *current* active/queue
    # state, so switching games or reordering the queue mid-decode cannot
    # paint a stale image onto the wrong row.  When the owner widget is
    # destroyed, Qt disconnects this receiver and late completions are
    # dropped silently; the shared pool itself is never stopped here.

    def _sync_active_artwork(self, appid_value) -> None:
        requested = _canonical_appid(appid_value)
        thumbnail = getattr(self, "active_thumbnail", None)
        if requested == self._active_appid:
            # Same game as last tick: no lookup/decode/I/O at all.  Only
            # adopt a now-cached image (e.g. decoded for a queue row).
            if requested is not None and thumbnail is not None and not thumbnail.has_artwork():
                cached = self._cached_artwork_image(requested)
                if cached is not None:
                    thumbnail.set_artwork_image(cached)
            return
        self._active_appid = requested
        if thumbnail is None:
            return
        cached = self._cached_artwork_image(requested) if requested is not None else None
        thumbnail.set_artwork_image(cached)
        if requested is not None and cached is None:
            self._request_artwork(requested)

    def _cached_artwork_image(self, appid: str) -> QImage | None:
        image = self._artwork_cache.get(appid)
        if image is not None:
            self._artwork_cache.move_to_end(appid)
        return image

    def _remember_artwork_miss(self, appid: str) -> None:
        self._artwork_misses[appid] = True
        self._artwork_misses.move_to_end(appid)
        while len(self._artwork_misses) > _ARTWORK_MISS_LIMIT:
            self._artwork_misses.popitem(last=False)

    def _artwork_source(self, appid: str) -> tuple[str, object] | None:
        return _cached_artwork_source(appid)

    def _request_artwork(self, appid: str) -> None:
        """Start at most one bounded decode per AppID for this widget."""
        if (
            appid in self._artwork_cache
            or appid in self._artwork_misses
            or appid in self._artwork_inflight
        ):
            return
        source = self._artwork_source(appid)
        if source is None:
            self._remember_artwork_miss(appid)
            return
        self._artwork_job_seq += 1
        job_id = self._artwork_job_seq
        signals = _ArtworkSignals()
        signals.ready.connect(self._on_artwork_decoded)
        runnable = _ArtworkDecodeRunnable(job_id, appid, source[0], source[1], signals)
        self._artwork_jobs[job_id] = signals
        self._artwork_inflight[appid] = job_id
        try:
            self._artwork_pool.start(runnable)
        except Exception:
            logging.getLogger(__name__).debug("Artwork decode could not start", exc_info=True)
            self._artwork_jobs.pop(job_id, None)
            self._artwork_inflight.pop(appid, None)
            self._remember_artwork_miss(appid)

    def _on_artwork_decoded(self, appid: str, job_id: int) -> None:
        """GUI-thread completion: cache the image, apply by current AppID."""
        signals = self._artwork_jobs.pop(int(job_id), None)
        if signals is None:
            return
        if self._artwork_inflight.get(appid) == job_id:
            del self._artwork_inflight[appid]
        image = getattr(signals, "_image", None)
        if image is None or image.isNull():
            self._remember_artwork_miss(appid)
            return
        self._artwork_cache[appid] = image
        self._artwork_cache.move_to_end(appid)
        while len(self._artwork_cache) > _ARTWORK_CACHE_LIMIT:
            self._artwork_cache.popitem(last=False)
        self._apply_artwork(appid, image)

    def _apply_artwork(self, appid: str, image: QImage) -> None:
        thumbnail = getattr(self, "active_thumbnail", None)
        if thumbnail is not None and self._active_appid == appid:
            thumbnail.set_artwork_image(image)
        for row_appid, row_thumbnail in zip(self._queue_appids, self._queue_thumbnails):
            if row_appid == appid:
                row_thumbnail.set_artwork_image(image)

    # -- internal helpers ------------------------------------------------------

    @staticmethod
    def _normalize_phase(phase) -> str:
        key = str(phase or download_status.IDLE).strip().lower().replace("-", "_").replace(" ", "_")
        return _PHASE_ALIASES.get(key, key or download_status.IDLE)

    @staticmethod
    def _parse_status_text(text: str) -> tuple[str | None, str | None]:
        """Split a session status line into (known verb, job label)."""
        cleaned = " ".join(str(text or "").split())
        if not cleaned:
            return None, None
        if ":" in cleaned:
            prefix, rest = cleaned.split(":", 1)
            prefix, rest = prefix.strip(), rest.strip()
            verb = _STATUS_VERBS.get(prefix.lower())
            if prefix and rest and len(prefix) <= 40:
                return verb, rest
            return verb, None
        return None, cleaned

    def _phase_display_text(self, phase: str) -> str:
        if phase == download_status.RUNNING:
            return self._phase_verb or "Downloading"
        if phase == download_status.PAUSED:
            return "Paused"
        if phase == download_status.CANCELLING:
            return "Cancelling"
        if phase == download_status.COMPLETED:
            return "Completed"
        if phase == download_status.FAILED:
            return "Failed"
        if phase == download_status.IDLE:
            return "Idle"
        return phase.replace("_", " ").title() or "Downloading"

    def _placeholder_title(self, phase: str) -> str:
        return {
            download_status.RUNNING: "Download in progress",
            download_status.PAUSED: "Paused download",
            download_status.CANCELLING: "Cancelling download",
            download_status.COMPLETED: "Completed download",
            download_status.FAILED: "Failed download",
        }.get(phase, "Download in progress")

    def _refresh_active_texts(self, phase: str) -> None:
        title = self._active_name or self._derived_name or self._placeholder_title(phase)
        self.title_label.setText(title)
        self.title_label.setAccessibleName(title)

        phase_text = self._phase_display_text(phase)
        self.phase_label.setText(phase_text)
        self._refresh_phase_style(failed=phase == download_status.FAILED)
        self.active_card.setAccessibleName(f"{phase_text}: {title}")

        subtitle = self._active_subtitle
        if not subtitle and phase == download_status.FAILED:
            subtitle = "Download failed"
        self.subtitle_label.setText(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))
        self.subtitle_label.setAccessibleName(subtitle)

        # Explicit host detail wins; otherwise the activity parsed from the
        # raw speed line (hashing/file/validating narration) sits here.
        detail_text = self._active_detail or getattr(self, "_activity_text", "")
        _stats = getattr(self, "_current_stats", None)
        _wire_total = 0
        if isinstance(_stats, dict):
            try:
                _wire_total = int(_stats.get("wire_planned") or 0)
            except (TypeError, ValueError):
                _wire_total = 0
        _show_wire = isinstance(_stats, dict) and _wire_total > 0
        self.wire_label.setVisible(_show_wire)
        self.wire_bar.setVisible(_show_wire)
        if _show_wire:
            try:
                _wire_done = int(_stats.get("wire_completed") or 0)
            except (TypeError, ValueError):
                _wire_done = 0
            self.wire_label.setText(
                f"Downloading data {format_size(_wire_done)} / {format_size(_wire_total)}"
            )
            self.wire_bar.setValue(
                max(0, min(1000, round(1000 * _wire_done / _wire_total)))
            )
            if self._progress_value is not None:
                _prefix = f"Updating files {self._progress_value}%"
                detail_text = f"{_prefix} — {detail_text}" if detail_text else _prefix
            _eta = str(_stats.get("eta_text") or "")
            if detail_text and _eta.endswith("remaining"):
                detail_text = f"{detail_text} · Estimated {_eta}"
        self.detail_label.setText(detail_text)
        self.detail_label.setVisible(bool(detail_text))
        self.detail_label.setAccessibleName(detail_text)

        if self._progress_visible and self._progress_value is not None:
            self.percent_label.setText(f"{self._progress_value}%")
            self.percent_label.setVisible(True)
        else:
            self.percent_label.setText("")
            self.percent_label.setVisible(False)

        self.progress_bar.setVisible(self._progress_visible)

    def _refresh_phase_style(self, *, failed: bool) -> None:
        color = self._danger_ink_css if failed else self._accent_ink_css
        self.phase_label.setStyleSheet(
            f"color: {color}; font-size: 10px; font-weight: 700;"
            " background: transparent; border: none;"
        )

    def _apply_progress_style(self, *, failed: bool) -> None:
        fill = _css(self._danger_fill) if failed else _css(self._accent_fill)
        self.progress_bar.setStyleSheet(
            "QProgressBar {"
            f" background-color: {self._track_css};"
            " border: none; border-radius: 3px; min-height: 6px; max-height: 6px;"
            "}"
            f"QProgressBar::chunk {{ background-color: {fill}; border-radius: 3px; }}"
        )

    def _apply_control_state(self) -> None:
        phase = self._rendered_phase or download_status.RUNNING
        show = self._last_controls_visible and phase in (
            download_status.RUNNING,
            download_status.PAUSED,
            download_status.CANCELLING,
        )
        enabled = show and phase in (download_status.RUNNING, download_status.PAUSED)

        pause_text = "Resume" if phase == download_status.PAUSED else (self._last_pause_label or "Pause")
        self.pause_button.setText(pause_text)
        pause_description = "Resume download" if pause_text == "Resume" else "Pause download"
        self.pause_button.setAccessibleName(pause_description)
        self.pause_button.setToolTip(pause_description)

        for button in (self.pause_button, self.cancel_button):
            button.setVisible(show)
            button.setEnabled(enabled)
            button.setCursor(
                Qt.CursorShape.PointingHandCursor if enabled else Qt.CursorShape.ArrowCursor
            )

    def _show_active_card(self, show: bool) -> None:
        self.active_card.setVisible(show)
        self._idle_shown = not show
        self.idle_banner.setVisible(not show)
        self.empty_label.setVisible(not show)
        self._refresh_idle_actions()

    def _refresh_idle_actions(self) -> None:
        show = bool(getattr(self, "_idle_actions_enabled", False)) and bool(
            getattr(self, "_idle_shown", False)
        )
        settings_button = getattr(self, "settings_button", None)
        if settings_button is not None:
            settings_button.setVisible(show)

    def _set_speed_visible(self, show: bool) -> None:
        self._stats_row.setVisible(show)

    def _primary_button_style(self, object_name: str = "pauseButton", *, focus_css: str | None = None) -> str:
        selector = f"QPushButton#{object_name}"
        fill = _css(self._accent_fill)
        ink = _css(_ensure_contrast(self._on_accent, self._accent_fill, 4.5))
        if self._is_light:
            hover_fill = _css(_blend(self._accent_fill, QColor(0, 0, 0), 0.10))
            pressed_fill = _css(_blend(self._accent_fill, QColor(0, 0, 0), 0.20))
        else:
            hover_fill = _css(_blend(self._accent_fill, QColor(255, 255, 255), 0.10))
            pressed_fill = _css(_blend(self._accent_fill, QColor(0, 0, 0), 0.08))
        disabled_bg = _rgba(self._overlay_rgb, 0.10)
        disabled_text = _css(_ensure_contrast(self._faint_css_color(), QColor(self._overlay_rgb), 3.0))
        focus_color = focus_css or self._accent_ink_css
        # Flat fill only: the transparent border reserves the focus ring's
        # space so keyboard focus never shifts the layout.
        return (
            f"{selector} {{"
            f" background-color: {fill}; color: {ink};"
            " border: 2px solid transparent; border-radius: 9px;"
            " padding: 6px 16px; font-size: 12px; font-weight: 700;"
            "}"
            f"{selector}:hover {{ background-color: {hover_fill}; }}"
            f"{selector}:pressed {{ background-color: {pressed_fill}; }}"
            f"{selector}:focus {{ border: 2px solid {focus_color}; }}"
            f"{selector}:disabled {{"
            f" background-color: {disabled_bg}; color: {disabled_text};"
            " border: 2px solid transparent;"
            "}"
        )

    def _settings_button_style(self) -> str:
        """Secondary idle-banner button, light ink on the banner's dark left."""
        white = QColor(255, 255, 255)
        return (
            "QPushButton#settingsButton {"
            f" background-color: {_rgba(white, 0.12)};"
            f" color: {self._banner_text_css};"
            " border: 2px solid transparent; border-radius: 9px;"
            " padding: 6px 14px; font-size: 12px; font-weight: 600;"
            "}"
            f"QPushButton#settingsButton:hover {{ background-color: {_rgba(white, 0.20)}; }}"
            f"QPushButton#settingsButton:pressed {{ background-color: {_rgba(white, 0.28)}; }}"
            f"QPushButton#settingsButton:focus {{ border: 2px solid {self._banner_text_css}; }}"
        )

    def _secondary_button_style(self) -> str:
        hover_bg = _rgba(self._overlay_rgb, 0.16 if not self._is_light else 0.12)
        pressed_bg = _rgba(self._overlay_rgb, 0.22 if not self._is_light else 0.18)
        idle_bg = _rgba(self._overlay_rgb, 0.08 if not self._is_light else 0.06)
        disabled_text = _css(_ensure_contrast(self._faint_css_color(), self._card_color, 3.0))
        return (
            "QPushButton#cancelButton {"
            f" background-color: {idle_bg};"
            f" color: {self._text_css};"
            " border: 2px solid transparent; border-radius: 9px;"
            " padding: 6px 16px; font-size: 12px; font-weight: 600;"
            "}"
            f"QPushButton#cancelButton:hover {{ background-color: {hover_bg}; }}"
            f"QPushButton#cancelButton:pressed {{ background-color: {pressed_bg}; }}"
            f"QPushButton#cancelButton:focus {{ border: 2px solid {self._accent_ink_css}; }}"
            "QPushButton#cancelButton:disabled {"
            " background-color: transparent;"
            f" color: {disabled_text}; border: 2px solid transparent;"
            "}"
        )

    def _faint_css_color(self) -> QColor:
        """Solid approximation of the faint text colour (for contrast math)."""
        return _blend(self._overlay_rgb, self._card_color, 0.38 if self._is_light else 0.40)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        thumbnail = getattr(self, "active_thumbnail", None)
        if thumbnail is None:
            return
        width = self.width()
        size = 48 if width < 300 else 56 if width < 360 else 64
        if thumbnail.width() != size or thumbnail.height() != size:
            thumbnail.setFixedSize(size, size)


__all__ = ["DownloadsPreview"]
