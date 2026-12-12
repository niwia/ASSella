"""Deterministic drifting star flecks shared by the title bar and Downloads sky.

A :class:`StarField` is pure geometry and motion maths: no widget, no timer,
no settings.  The host owns visibility and a bounded (~60 ms) ``QTimer`` and
passes the elapsed seconds into :meth:`StarField.draw` during its normal paint
pass, so repaints stay cheap and nothing polls settings per frame.

Stars sit in three layers that drift at different speeds (a few of them also
softly haloed), wrapping continuously within their region.  Because positions
wrap on the region span -- not on a 2*pi phase -- a star never jumps when a
faster layer laps a slower one.  Positions come from an integer hash, so
repainting never reshuffles the sky and two hosts with the same seed look
identical.
"""

from __future__ import annotations

import math

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QPainter

_TAU = 2.0 * math.pi

# Normalised horizontal drift per second for the far/mid/near layers.
_LAYER_DRIFT = (0.004, 0.008, 0.014)


def _unit(seed: int) -> float:
    """Deterministic 0..1 value for an integer seed (no RNG state)."""
    value = (seed * 1103515245 + 12345) & 0x7FFFFFFF
    value ^= value >> 13
    value = (value * 1274126177) & 0x7FFFFFFF
    return ((value >> 8) & 0xFFFF) / 65535.0


def prefers_reduced_motion() -> bool:
    """Best-effort reduce-motion preference, read at timer sync, never paint.

    The app has no dedicated switch yet, so honour the conventional keys if a
    profile or theme supplies them.  Exception-safe for headless use.
    """
    try:
        from utils.settings import get_settings

        settings = get_settings()
        for key in ("reduce_motion", "reduced_motion", "disable_animations"):
            if settings.value(key, False, type=bool):
                return True
        return settings.value("animations_enabled", True, type=bool) is False
    except Exception:
        return False


def fleck_color(is_light: bool, alpha: int = 255) -> QColor:
    """Star ink that reads on a light canvas (dark flecks) or a dark one."""
    color = QColor(28, 34, 44) if is_light else QColor(255, 255, 255)
    color.setAlpha(max(0, min(255, int(alpha))))
    return color


class StarField:
    """A small Milky-Way band of drifting, twinkling star flecks."""

    def __init__(
        self,
        count: int = 26,
        seed: int = 7,
        *,
        region: tuple[float, float, float, float] = (0.0, 1.0, 0.0, 1.0),
        max_radius: float = 1.4,
        band: float = 0.30,
        twinkle_share: int = 3,
    ) -> None:
        """``region`` is ``(x0, x1, y0, y1)`` in normalised widget coordinates.

        Stars cluster around a diagonal band through the region (the Milky
        Way), every ``twinkle_share``-th one slowly pulsing while the rest
        hold a steady brightness, and a few carry a soft halo.
        """
        x0, x1, y0, y1 = (float(value) for value in region)
        span_x = max(0.0, x1 - x0)
        span_y = max(0.0, y1 - y0)
        share = max(1, int(twinkle_share))
        stars = []
        for index in range(max(0, int(count))):
            base = int(seed) + index * 53
            u = _unit(base)
            v = _unit(base + 11)
            w = _unit(base + 23)
            # x is kept region-relative; draw() wraps it on span_x so the
            # drift never leaves the region (or jumps at a wrap).
            x = span_x * u
            centre = 0.30 + 0.45 * u
            y = y0 + span_y * min(1.0, max(0.0, centre + (v - 0.5) * band * 2.0))
            layer = index % len(_LAYER_DRIFT)
            drift = _LAYER_DRIFT[layer]
            if _unit(base + 67) < 0.35:
                drift = -drift
            # Layered depth: the faster near layer is a touch larger and
            # brighter than the slow far one, so parallax reads at a glance.
            depth = (0.72, 1.0, 1.28)[layer]
            radius = (0.5 + w * max(0.1, float(max_radius))) * depth
            base_alpha = int(
                min(255.0, (55 + 95 * _unit(base + 37)) * (0.82, 1.0, 1.12)[layer])
            )
            stars.append(
                (
                    x,
                    y,
                    radius,
                    base_alpha,
                    index % share == 0,
                    _unit(base + 41) * _TAU,
                    0.55 + 0.75 * _unit(base + 59),
                    drift,
                    index % 7 == 0,
                )
            )
        self._stars = tuple(stars)
        self._x0 = x0
        self._span_x = span_x

    def __len__(self) -> int:
        return len(self._stars)

    def draw(
        self,
        painter: QPainter,
        width: float,
        height: float,
        *,
        color: QColor,
        elapsed: float = 0.0,
        alpha_scale: float = 1.0,
    ) -> int:
        """Paint the field into ``width`` x ``height``; returns flecks drawn.

        ``elapsed`` is seconds of animation time.  Allocation-light: one
        reusable colour, small integer alpha maths, no gradients and no
        per-star objects.
        """
        if painter is None or width <= 0 or height <= 0:
            return 0
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        tint = QColor(color)
        if not tint.isValid():
            tint = QColor(255, 255, 255)
        scale = max(0.0, float(alpha_scale))
        now = float(elapsed)
        if not math.isfinite(now):
            now = 0.0
        span_x = self._span_x
        x0 = self._x0
        drawn = 0
        for (
            x_rel,
            y_n,
            radius,
            base_alpha,
            twinkles,
            offset,
            twinkle_speed,
            drift,
            halo,
        ) in self._stars:
            x = x0
            if span_x > 0.0:
                x += (x_rel + drift * now) % span_x

            alpha = base_alpha
            if twinkles:
                alpha = int(
                    base_alpha * (0.62 + 0.38 * math.sin(now * twinkle_speed + offset))
                )
            alpha = int(alpha * scale)
            if alpha <= 2:
                continue
            px, py = x * width, y_n * height
            if halo:
                glow = int(alpha * 0.20)
                if glow > 2:
                    tint.setAlpha(glow)
                    painter.setBrush(tint)
                    glow_r = radius * 3.6
                    painter.drawEllipse(
                        QRectF(px - glow_r, py - glow_r, glow_r * 2.0, glow_r * 2.0)
                    )
                glow = int(alpha * 0.09)
                if glow > 1:
                    tint.setAlpha(glow)
                    painter.setBrush(tint)
                    glow_r = radius * 6.8
                    painter.drawEllipse(
                        QRectF(px - glow_r, py - glow_r, glow_r * 2.0, glow_r * 2.0)
                    )
            tint.setAlpha(min(255, alpha))
            painter.setBrush(tint)
            painter.drawEllipse(QRectF(px - radius, py - radius, radius * 2.0, radius * 2.0))
            drawn += 1
        painter.restore()
        return drawn


__all__ = ["StarField", "fleck_color", "prefers_reduced_motion"]
