from __future__ import annotations

import math
import random
import time
from typing import Callable, List, Optional

from PyQt6.QtCore import QObject, QPointF, QRectF, QTimer, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter, QPen, QPixmap, QRadialGradient


class SnowFlake:
    __slots__ = (
        "x",
        "y",
        "radius",
        "speed_y",
        "drift_amp",
        "drift_freq",
        "drift_phase",
        "layer",
        "sprite_idx",
    )

    def __init__(self, w: float, h: float, layer: int):
        self.x = random.uniform(0, max(w, 100))
        self.y = random.uniform(0, max(h, 100))
        self.drift_phase = random.uniform(0, math.tau)
        self.drift_freq = random.uniform(0.6, 1.4)
        self.layer = layer

        if layer == 0:
            self.radius = random.uniform(1.1, 1.8)
            self.speed_y = random.uniform(14.0, 26.0)
            self.drift_amp = random.uniform(6.0, 12.0)
            self.sprite_idx = 0  # Crisp distant dot
        elif layer == 1:
            self.radius = random.uniform(2.0, 3.4)
            self.speed_y = random.uniform(22.0, 38.0)
            self.drift_amp = random.uniform(10.0, 20.0)
            self.sprite_idx = 3 if random.random() < 0.25 else 1  # Crystal or soft puff
        else:
            self.radius = random.uniform(3.8, 5.6)
            self.speed_y = random.uniform(32.0, 52.0)
            self.drift_amp = random.uniform(16.0, 30.0)
            self.sprite_idx = 2  # Foreground bokeh puff


class SnowEngine(QObject):
    """60 FPS snow particle engine with sprite caching, wind, and window-movement inertia."""

    def __init__(
        self,
        target_widget,
        flake_count: int = 75,
        on_flake_landed: Optional[Callable[[float, float], None]] = None,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent or target_widget)
        self._target = target_widget
        self._flake_count = max(20, min(flake_count, 150))
        self._on_flake_landed = on_flake_landed
        self._flakes: List[SnowFlake] = []
        self._sprites: List[QPixmap] = []
        self._last_w = 0.0
        self._last_h = 0.0
        self._last_time = 0.0

        # Shared ambient wind + window-drag inertia
        self._wind_phase = random.uniform(0, math.tau)
        self._impulse_vx = 0.0
        self._impulse_vy = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS
        self._timer.timeout.connect(self._on_tick)
        self._running = False

    def set_landing_callback(
        self, callback: Optional[Callable[[float, float], None]]
    ) -> None:
        self._on_flake_landed = callback

    def apply_window_impulse(self, dx: float, dy: float) -> None:
        """Push snow opposite to window movement (snowglobe inertia)."""
        if not self._running:
            return
        # Clamp per-event delta so monitor jumps don't launch flakes offscreen
        dx = max(-60.0, min(60.0, dx))
        dy = max(-60.0, min(60.0, dy))
        self._impulse_vx = max(-240.0, min(240.0, self._impulse_vx - dx * 5.5))
        self._impulse_vy = max(-180.0, min(180.0, self._impulse_vy - dy * 4.5))

    def start(self) -> None:
        if not self._running:
            self._running = True
            self._last_time = time.perf_counter()
            self._timer.start()
            if self._target:
                self._target.update()

    def stop(self) -> None:
        if self._running:
            self._running = False
            self._timer.stop()
            if self._target:
                self._target.update()

    def is_running(self) -> bool:
        return self._running

    def _ensure_sprites(self) -> None:
        if self._sprites:
            return

        def _make_radial(size: int, c0: QColor, c1: QColor) -> QPixmap:
            pm = QPixmap(size, size)
            pm.fill(Qt.GlobalColor.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            r = size * 0.5
            grad = QRadialGradient(r, r, r)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(0.55, c1)
            grad.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(grad))
            p.drawEllipse(0, 0, size, size)
            p.end()
            return pm

        # 0: distant icy micro-dot, 1: soft white puff, 2: foreground bokeh
        s0 = _make_radial(12, QColor(215, 235, 255, 160), QColor(215, 235, 255, 70))
        s1 = _make_radial(16, QColor(255, 255, 255, 220), QColor(235, 246, 255, 115))
        s2 = _make_radial(24, QColor(255, 255, 255, 235), QColor(240, 248, 255, 105))

        # 3: delicate 6-pointed snow crystal
        s3 = QPixmap(20, 20)
        s3.fill(Qt.GlobalColor.transparent)
        p = QPainter(s3)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = 10.0, 10.0
        p.setPen(
            QPen(
                QColor(240, 248, 255, 215),
                1.3,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
            )
        )
        for k in range(3):
            ang = k * (math.pi / 3.0)
            dx, dy = math.cos(ang) * 7.5, math.sin(ang) * 7.5
            p.drawLine(QPointF(cx - dx, cy - dy), QPointF(cx + dx, cy + dy))
        p.end()

        self._sprites = [s0, s1, s2, s3]

    def _ensure_flakes(self, w: float, h: float) -> None:
        if (
            len(self._flakes) == self._flake_count
            and abs(w - self._last_w) < 40
            and abs(h - self._last_h) < 40
        ):
            return
        self._last_w = w
        self._last_h = h
        self._flakes.clear()
        bg_count = int(self._flake_count * 0.40)
        mid_count = int(self._flake_count * 0.45)
        fg_count = self._flake_count - bg_count - mid_count
        for _ in range(bg_count):
            self._flakes.append(SnowFlake(w, h, layer=0))
        for _ in range(mid_count):
            self._flakes.append(SnowFlake(w, h, layer=1))
        for _ in range(fg_count):
            self._flakes.append(SnowFlake(w, h, layer=2))

    def _on_tick(self) -> None:
        if not self._running or not self._target:
            return
        if not self._target.isVisible() or self._target.isMinimized():
            return
        self._target.update()

    def paint(self, painter: QPainter, w: float, h: float) -> None:
        if w <= 0 or h <= 0:
            return
        self._ensure_sprites()
        self._ensure_flakes(w, h)

        now = time.perf_counter()
        dt = (now - self._last_time) if self._last_time > 0 else 0.016
        self._last_time = now
        dt = min(0.08, max(0.001, dt))

        # Ambient breeze + exponential decay on window-drag impulse
        self._wind_phase = (self._wind_phase + 0.35 * dt) % math.tau
        wind_vx = math.sin(self._wind_phase) * 14.0
        decay = math.exp(-4.5 * dt)
        self._impulse_vx *= decay
        self._impulse_vy *= decay
        if abs(self._impulse_vx) < 0.2:
            self._impulse_vx = 0.0
        if abs(self._impulse_vy) < 0.2:
            self._impulse_vy = 0.0

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        for flake in self._flakes:
            # Foreground flakes react more strongly to wind & window movement
            depth_scale = 0.45 + 0.35 * flake.layer

            flake.x += (wind_vx + self._impulse_vx) * depth_scale * dt
            flake.y += (flake.speed_y + self._impulse_vy * depth_scale) * dt
            flake.drift_phase = (flake.drift_phase + flake.drift_freq * dt) % math.tau
            sway_x = flake.x + math.sin(flake.drift_phase) * flake.drift_amp

            # Wrap smoothly with drift_amp margin (no popping)
            margin = flake.drift_amp + flake.radius
            if flake.x < -margin:
                flake.x = w + margin
            elif flake.x > w + margin:
                flake.x = -margin

            if flake.y > h + flake.radius:
                if self._on_flake_landed and 0.0 <= sway_x <= w:
                    self._on_flake_landed(sway_x / w, 0.28 + 0.14 * flake.layer)
                flake.y = -flake.radius * 2.0
                flake.x = random.uniform(0, w)
            elif flake.y < -flake.radius * 4.0:
                flake.y = h + flake.radius

            d = flake.radius * 2.0
            painter.drawPixmap(
                QRectF(sway_x - flake.radius, flake.y - flake.radius, d, d),
                self._sprites[flake.sprite_idx],
                QRectF(self._sprites[flake.sprite_idx].rect()),
            )

        painter.restore()
