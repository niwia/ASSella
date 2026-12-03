import math
import os
from PyQt6.QtCore import Qt, QTimer, QRectF, QPointF
from PyQt6.QtGui import (
    QPainter,
    QPainterPath,
    QColor,
    QLinearGradient,
    QRadialGradient,
    QBrush,
    QPen,
    QPolygonF,
    QPixmap,
)
from PyQt6.QtWidgets import QProgressBar
from utils.paths import Paths


class AnimatedProgressBar(QProgressBar):
    """A modular download progress bar supporting custom animations:
    - Standard: Sleek theme accent fill
    - Retro Ghost: Retro floating white ghost leaving a misty fog trail (no capsule)
    - Pac-Man: Classic chomping Pac-Man eating dots at gentle speed, with pitch-black eaten path
    - Flying Witch: Scarlet-robed witch on broomstick with shimmering stardust trail
    - Goku (Kamehameha): Pixel-art Goku at the start unleashing a surging Kamehameha beam (no capsule)
    - Sonic: Blue blur spin-dashing with authentic sprites along Green Hill Zone collecting floating rings
    - Super Mario: Authentic 8-bit Mario leaping past rotating golden coins from NES
    - Shinobi Duel: Ninja rushing forward and clashing swords with defending Samurai at progress tip
    - Nyan Cat: Flying Pop-Tart cat leaving an undulating 6-color rainbow in space (no capsule)
    - Mega Man: Charging and firing a charged Mega Buster plasma beam (no capsule)
    - Pokémon: Spinning Pokéball tracking forward past patches of tall grass
    - City Drive: Retro sports car driving forward while skyline buildings scroll in reverse
    - Jack-o'-Lantern: Carved glowing mini pumpkin runner
    """

    def __init__(self, main_window=None, parent=None):
        super().__init__(parent or main_window)
        self.main_window = main_window
        self.setFixedHeight(16)
        self.setTextVisible(False)
        self._phase = 0.0

        # Sprite caches
        self._goku_fire_pm = None
        self._goku_charge_pm = None
        self._sonic_stand_pm = None
        self._sonic_spin_pms = []
        self._mario_jump_pm = None
        self._mario_coin_pm = None
        self._shinobi_run_pms = []
        self._shinobi_atk_pms = []
        self._samurai_shield_pms = []

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(40)  # ~25 FPS
        self._anim_timer.timeout.connect(self._on_tick)

    def _get_anim_mode(self) -> str:
        try:
            settings = None
            if self.main_window and hasattr(self.main_window, "settings") and self.main_window.settings:
                settings = self.main_window.settings
            else:
                from utils.settings import get_settings
                settings = get_settings()

            saved_mode = settings.value("download_animation", "", type=str) if settings else ""
            if saved_mode and saved_mode != "standard":
                return saved_mode

            preset = settings.value("material_preset", "ocean", type=str) if settings else "ocean"
            if preset == "christmas":
                return "santa"
            if preset == "halloween":
                return "lantern"
            return saved_mode or "standard"
        except Exception:
            return "standard"

    def _get_accent(self) -> str:
        try:
            if self.main_window and hasattr(self.main_window, "accent_color") and self.main_window.accent_color:
                return self.main_window.accent_color
            from utils.settings import get_settings
            return get_settings().value("accent_color", "#C06C84")
        except Exception:
            return "#C06C84"

    def setVisible(self, visible: bool) -> None:
        super().setVisible(visible)
        if visible:
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            if self._anim_timer.isActive():
                self._anim_timer.stop()

    def _on_tick(self) -> None:
        if not self.isVisible():
            self._anim_timer.stop()
            return
        self._phase += 1.0
        if self._phase > 10000:
            self._phase = 0.0
        self.update()

    # -------------------------------------------------------------
    # Lazy Sprite Loaders
    # -------------------------------------------------------------
    def _load_goku_sprites(self) -> None:
        if self._goku_fire_pm is None:
            fire_path = str(Paths.resource("goku/goku_fire.png"))
            if os.path.exists(fire_path):
                self._goku_fire_pm = QPixmap(fire_path)
        if self._goku_charge_pm is None:
            charge_path = str(Paths.resource("goku/goku_charge.png"))
            if os.path.exists(charge_path):
                self._goku_charge_pm = QPixmap(charge_path)

    def _load_sonic_sprites(self) -> None:
        if self._sonic_stand_pm is None:
            p = str(Paths.resource("sonic/sonic_stand.png"))
            if os.path.exists(p):
                self._sonic_stand_pm = QPixmap(p)
        if not self._sonic_spin_pms:
            for i in range(1, 5):
                p = str(Paths.resource(f"sonic/sonic_spin_{i}.png"))
                if os.path.exists(p):
                    self._sonic_spin_pms.append(QPixmap(p))

    def _load_mario_sprites(self) -> None:
        if self._mario_jump_pm is None:
            p = str(Paths.resource("mario/mario_jump.png"))
            if os.path.exists(p):
                self._mario_jump_pm = QPixmap(p)
        if self._mario_coin_pm is None:
            p = str(Paths.resource("mario/mario_coin.png"))
            if os.path.exists(p):
                self._mario_coin_pm = QPixmap(p)

    def _load_shinobi_sprites(self) -> None:
        if not self._shinobi_run_pms:
            for i in range(8):
                p = str(Paths.resource(f"shinobi/shinobi_run_{i}.png"))
                if os.path.exists(p):
                    self._shinobi_run_pms.append(QPixmap(p))
        if not self._shinobi_atk_pms:
            for i in range(5):
                p = str(Paths.resource(f"shinobi/shinobi_attack_{i}.png"))
                if os.path.exists(p):
                    self._shinobi_atk_pms.append(QPixmap(p))
        if not self._samurai_shield_pms:
            for i in range(4):
                p = str(Paths.resource(f"shinobi/samurai_shield_{i}.png"))
                if os.path.exists(p):
                    self._samurai_shield_pms.append(QPixmap(p))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = self.rect()
        w = float(rect.width())
        h = float(rect.height())
        r = h / 2.0

        accent_hex = self._get_accent()
        accent_color = QColor(accent_hex)
        anim_mode = self._get_anim_mode()

        # Modes that have NO background capsule/cylinder (pure animation on transparent canvas)
        no_capsule_modes = ("goku", "ghost", "nyancat", "megaman")

        # 1. Background Track (if applicable)
        if anim_mode not in no_capsule_modes:
            track_path = QPainterPath()
            track_path.addRoundedRect(QRectF(0, 0, w, h), r, r)

            if anim_mode == "pacman":
                painter.fillPath(track_path, QColor(0, 0, 0, 255))
                painter.setPen(QPen(QColor(33, 33, 222, 180), 1))
                painter.drawPath(track_path)
            elif anim_mode == "witch":
                painter.fillPath(track_path, QColor(5, 5, 8, 255))
                painter.setPen(QPen(QColor(140, 80, 220, 70), 1))
                painter.drawPath(track_path)
            elif anim_mode == "sonic":
                painter.fillPath(track_path, QColor(8, 15, 28, 240))
                painter.setPen(QPen(QColor(46, 204, 113, 80), 1))
                painter.drawPath(track_path)
            elif anim_mode == "mario":
                painter.fillPath(track_path, QColor(92, 148, 252, 40))
                painter.setPen(QPen(QColor(92, 148, 252, 120), 1))
                painter.drawPath(track_path)
            elif anim_mode == "shinobi":
                painter.fillPath(track_path, QColor(10, 18, 14, 250))
                painter.setPen(QPen(QColor(46, 213, 115, 80), 1))
                painter.drawPath(track_path)
            elif anim_mode == "pokemon":
                painter.fillPath(track_path, QColor(16, 24, 20, 240))
                painter.setPen(QPen(QColor(46, 213, 115, 75), 1))
                painter.drawPath(track_path)
            elif anim_mode == "car":
                painter.fillPath(track_path, QColor(10, 14, 23, 255))
                painter.setPen(QPen(QColor(50, 65, 90, 120), 1))
                painter.drawPath(track_path)
                self._draw_city_buildings(painter, w, h)
            elif anim_mode == "lantern":
                painter.fillPath(track_path, QColor(21, 13, 5, 230))
                painter.setPen(QPen(QColor(255, 117, 24, 70), 1))
                painter.drawPath(track_path)
            elif anim_mode == "santa":
                self._draw_christmas_express_backdrop(painter, track_path, w, h)
            else:
                painter.fillPath(track_path, QColor(255, 255, 255, 20))
                painter.setPen(QPen(QColor(255, 255, 255, 35), 1))
                painter.drawPath(track_path)

        # 2. Progress Calculation
        min_v = self.minimum()
        max_v = self.maximum()
        val = self.value()

        if min_v == max_v:
            # Indeterminate sliding capsule
            seg = max(w * 0.3, h * 3)
            phase = (self._phase * 0.015) % 1.0
            eased = (1.0 - math.cos(phase * math.pi * 2.0)) / 2.0
            x = -seg + (w + seg) * eased
            fill_path = QPainterPath()
            fill_path.addRoundedRect(QRectF(x, 0, seg, h), r, r)
            painter.fillPath(fill_path, accent_color)
            return

        if max_v <= min_v or val <= min_v:
            if anim_mode == "pacman":
                self._draw_pacman_dots(painter, 12.0, w - 6.0, h)
            elif anim_mode == "goku":
                self._draw_goku_character(painter, 0.0, h, charging=True)
            elif anim_mode == "sonic":
                self._draw_sonic_rings(painter, 14.0, w - 6.0, h)
                self._draw_sonic_runner(painter, 12.0, h, spinning=False)
            elif anim_mode == "mario":
                self._draw_mario_coins_ahead(painter, 14.0, w - 6.0, h)
                self._draw_mario_runner(painter, 10.0, h)
            elif anim_mode == "shinobi":
                self._draw_shinobi_duel(painter, 12.0, h, clashing=False)
            elif anim_mode == "santa":
                self._draw_christmas_express_train(painter, track_path, 22.0, w, h, idling=True)
                self._draw_christmas_express_foreground(painter, track_path, w, h)
            return

        progress_fraction = max(0.0, min(1.0, (val - min_v) / float(max_v - min_v)))
        prog_w = max(h, w * progress_fraction)

        # 3. Ahead Items in Unfinished Track
        if anim_mode == "pacman" and prog_w < w - 6:
            self._draw_pacman_dots(painter, prog_w + 6, w - 6, h)
        elif anim_mode == "sonic" and prog_w < w - 6:
            self._draw_sonic_rings(painter, prog_w + 10, w - 6, h)
        elif anim_mode == "mario" and prog_w < w - 6:
            self._draw_mario_coins_ahead(painter, prog_w + 10, w - 6, h)
        elif anim_mode == "pokemon" and prog_w < w - 6:
            self._draw_pokemon_tall_grass(painter, prog_w + 6, w - 4, h)

        # 4. Fill Progress Path
        clip_path = QPainterPath()
        if anim_mode in no_capsule_modes:
            clip_path.addRect(QRectF(0, 0, prog_w, h))
        else:
            clip_path.addRoundedRect(QRectF(0, 0, prog_w, h), r, r)

        painter.save()
        painter.setClipPath(clip_path)

        if anim_mode == "ghost":
            fog_grad = QLinearGradient(0, 0, prog_w, 0)
            fog_grad.setColorAt(0.0, QColor(255, 255, 255, 40))
            fog_grad.setColorAt(0.4, QColor(220, 240, 255, 140))
            fog_grad.setColorAt(0.85, QColor(255, 255, 255, 220))
            fog_grad.setColorAt(1.0, QColor(255, 255, 255, 250))
            painter.fillPath(clip_path, fog_grad)
        elif anim_mode == "pacman":
            arcade_grad = QLinearGradient(0, 0, prog_w, 0)
            arcade_grad.setColorAt(0.0, QColor(0, 0, 0, 255))
            arcade_grad.setColorAt(0.85, QColor(0, 0, 0, 255))
            arcade_grad.setColorAt(1.0, QColor(14, 20, 36, 255))
            painter.fillPath(clip_path, arcade_grad)
        elif anim_mode == "witch":
            witch_grad = QLinearGradient(0, 0, prog_w, 0)
            witch_grad.setColorAt(0.0, QColor(16, 7, 34, 230))
            witch_grad.setColorAt(0.6, QColor(42, 16, 78, 240))
            witch_grad.setColorAt(1.0, QColor(72, 28, 128, 250))
            painter.fillPath(clip_path, witch_grad)
            self._draw_stardust(painter, prog_w, h)
        elif anim_mode == "goku":
            self._draw_kamehameha_beam(painter, prog_w, h)
        elif anim_mode == "sonic":
            self._draw_sonic_green_hill(painter, prog_w, h)
        elif anim_mode == "nyancat":
            self._draw_nyan_rainbow(painter, prog_w, h)
        elif anim_mode == "mario":
            self._draw_mario_trail(painter, prog_w, h)
        elif anim_mode == "shinobi":
            self._draw_shinobi_trail(painter, prog_w, h)
        elif anim_mode == "megaman":
            self._draw_megaman_buster_beam(painter, prog_w, h)
        elif anim_mode == "pokemon":
            self._draw_pokemon_capture_stream(painter, prog_w, h)
        elif anim_mode == "car":
            self._draw_car_highway(painter, prog_w, h)
        elif anim_mode == "lantern":
            pumpkin_grad = QLinearGradient(0, 0, prog_w, 0)
            pumpkin_grad.setColorAt(0.0, QColor(180, 70, 0, 160))
            pumpkin_grad.setColorAt(0.7, QColor(230, 105, 15, 220))
            pumpkin_grad.setColorAt(1.0, QColor(255, 140, 20, 255))
            painter.fillPath(clip_path, pumpkin_grad)
        elif anim_mode == "santa":
            pass  # Drawn as coaches + locomotive below so the headlight extends past prog_w
        else:
            grad = QLinearGradient(0, 0, prog_w, 0)
            grad.setColorAt(0.0, accent_color)
            grad.setColorAt(1.0, accent_color.lighter(118))
            painter.fillPath(clip_path, grad)

            # Soft shimmer sweep across fill
            shimmer_phase = (self._phase * 0.02) % 1.0
            band = max(40.0, prog_w * 0.35)
            sx = -band + (prog_w + band) * shimmer_phase
            shimmer = QLinearGradient(sx, 0, sx + band, 0)
            shimmer.setColorAt(0.0, QColor(255, 255, 255, 0))
            shimmer.setColorAt(0.5, QColor(255, 255, 255, 55))
            shimmer.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.fillRect(QRectF(sx, 0, band, h), shimmer)

        painter.restore()

        # 5. Characters & Runners
        edge_x = min(w - 7.0, prog_w)

        if anim_mode == "ghost":
            self._draw_ghost(painter, edge_x, h)
        elif anim_mode == "pacman":
            self._draw_pacman(painter, edge_x, h)
        elif anim_mode == "witch":
            self._draw_witch(painter, edge_x, h)
        elif anim_mode == "goku":
            self._draw_goku_character(painter, prog_w, h, charging=False)
        elif anim_mode == "sonic":
            self._draw_sonic_runner(painter, edge_x, h, spinning=True)
        elif anim_mode == "nyancat":
            self._draw_nyan_cat_runner(painter, edge_x, h)
        elif anim_mode == "mario":
            self._draw_mario_runner(painter, edge_x, h)
        elif anim_mode == "shinobi":
            self._draw_shinobi_duel(painter, edge_x, h, clashing=True)
        elif anim_mode == "megaman":
            self._draw_megaman_character(painter, prog_w, h)
        elif anim_mode == "pokemon":
            self._draw_pokemon_ball_runner(painter, edge_x, h)
        elif anim_mode == "car":
            self._draw_car_runner(painter, min(w - 11.0, prog_w), h)
        elif anim_mode == "lantern":
            self._draw_lantern(painter, edge_x, h)
        elif anim_mode == "santa":
            nose_x = min(w - 7.0, prog_w)
            self._draw_christmas_express_train(painter, track_path, nose_x, w, h, idling=False)
            self._draw_christmas_express_foreground(painter, track_path, w, h)

    # -------------------------------------------------------------
    # Pac-Man Implementation
    # -------------------------------------------------------------
    def _draw_pacman_dots(self, painter: QPainter, start_x: float, end_x: float, h: float) -> None:
        spacing = 14.0
        shift = (self._phase * 0.4) % spacing
        cy = h / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffeaa7"))

        cur_x = end_x - shift
        while cur_x >= start_x:
            painter.drawEllipse(QPointF(cur_x, cy), 1.8, 1.8)
            cur_x -= spacing

    def _draw_pacman(self, painter: QPainter, edge_x: float, h: float) -> None:
        pr = 6.0
        cx = max(pr, edge_x - pr + 2.0)
        cy = h / 2.0

        mouth_angle = int(abs(math.sin(self._phase * 0.35)) * 40.0) + 2
        start_angle = mouth_angle * 16
        span_angle = (360 - mouth_angle * 2) * 16

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffe600"))
        painter.drawPie(QRectF(cx - pr, cy - pr, pr * 2.0, pr * 2.0), start_angle, span_angle)

    # -------------------------------------------------------------
    # Retro Ghost Implementation (Pure floating ghost with white fog)
    # -------------------------------------------------------------
    def _draw_ghost(self, painter: QPainter, edge_x: float, h: float) -> None:
        gw = 16.0
        gh = 13.0
        bob = math.sin(self._phase * 0.18) * 1.5
        cx = max(gw / 2.0, edge_x - gw / 2.0 + 1.0)
        cy = h / 2.0 + bob

        ghost_path = QPainterPath()
        ghost_path.moveTo(cx - 5.5, cy + 5.0)
        ghost_path.lineTo(cx - 5.5, cy - 1.0)
        ghost_path.cubicTo(cx - 5.5, cy - 6.5, cx + 5.5, cy - 6.5, cx + 5.5, cy - 1.0)
        ghost_path.lineTo(cx + 5.5, cy + 5.0)
        wave = math.sin(self._phase * 0.3) * 1.0
        ghost_path.quadTo(cx + 3.0, cy + 3.5 + wave, cx + 1.0, cy + 5.0)
        ghost_path.quadTo(cx - 1.5, cy + 3.5 - wave, cx - 3.5, cy + 5.0)
        ghost_path.lineTo(cx - 5.5, cy + 5.0)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawPath(ghost_path)

        painter.setBrush(QColor("#111116"))
        painter.drawEllipse(QRectF(cx - 3.8, cy - 3.0, 2.0, 2.8))
        painter.drawEllipse(QRectF(cx + 1.0, cy - 3.0, 2.0, 2.8))
        painter.drawEllipse(QRectF(cx - 1.2, cy + 1.0, 2.2, 2.5))

    # -------------------------------------------------------------
    # Flying Witch & Stardust Implementation
    # -------------------------------------------------------------
    def _draw_stardust(self, painter: QPainter, prog_w: float, h: float) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        limit = max(0, int(prog_w) - 6)
        for star_x in range(6, limit, 10):
            twinkle = abs(math.sin(self._phase * 0.18 + star_x * 0.45))
            star_y = (math.sin(star_x * 1.3) * 0.32 + 0.5) * (h - 4) + 2
            star_r = 1.0 + twinkle * 0.9

            if (star_x // 10) % 3 == 0:
                col = QColor(255, 238, 140, int(160 + twinkle * 95))
            elif (star_x // 10) % 3 == 1:
                col = QColor(220, 160, 255, int(150 + twinkle * 105))
            else:
                col = QColor(255, 255, 255, int(170 + twinkle * 85))

            painter.setBrush(col)
            painter.drawEllipse(QPointF(star_x, star_y), star_r, star_r)

    def _draw_witch(self, painter: QPainter, edge_x: float, h: float) -> None:
        bob = math.sin(self._phase * 0.22) * 1.6
        cx = max(10.0, edge_x - 6.0)
        cy = h / 2.0 + bob

        # Golden Straw Broomstick
        painter.setPen(QPen(QColor("#d35400"), 1.8))
        painter.drawLine(QPointF(cx - 8.0, cy + 3.0), QPointF(cx + 6.0, cy - 2.0))
        painter.setPen(Qt.PenStyle.NoPen)

        straw_poly = QPolygonF([
            QPointF(cx - 7.5, cy + 2.8),
            QPointF(cx - 12.0, cy + 1.2),
            QPointF(cx - 12.5, cy + 4.8),
        ])
        painter.setBrush(QColor("#f1c40f"))
        painter.drawPolygon(straw_poly)

        # Scarlet/Ruby Cloak
        flutter = math.sin(self._phase * 0.32) * 1.0
        cloak_poly = QPolygonF([
            QPointF(cx - 1.0, cy - 1.5),
            QPointF(cx + 2.5, cy + 0.5),
            QPointF(cx - 4.5 + flutter, cy + 4.5),
            QPointF(cx - 6.0, cy + 2.0),
        ])
        painter.setBrush(QColor("#ff3838"))
        painter.drawPolygon(cloak_poly)

        painter.setPen(QPen(QColor("#ffa502"), 0.8))
        painter.drawLine(QPointF(cx - 1.0, cy - 1.5), QPointF(cx + 2.5, cy + 0.5))
        painter.setPen(Qt.PenStyle.NoPen)

        # Face
        painter.setBrush(QColor("#f5cd79"))
        painter.drawEllipse(QPointF(cx + 1.0, cy - 2.0), 1.6, 1.6)

        # Charcoal Hat with Golden Buckle
        painter.setBrush(QColor("#1e272e"))
        painter.drawEllipse(QRectF(cx - 3.5, cy - 4.5, 7.0, 2.4))
        hat_cone = QPolygonF([
            QPointF(cx - 2.2, cy - 3.5),
            QPointF(cx + 2.2, cy - 3.5),
            QPointF(cx - 1.2, cy - 8.5),
        ])
        painter.drawPolygon(hat_cone)
        painter.setBrush(QColor("#f9ca24"))
        painter.drawRect(QRectF(cx - 1.0, cy - 4.5, 2.0, 1.2))

    # -------------------------------------------------------------
    # Goku & Kamehameha (No cylinder background, pure blast)
    # -------------------------------------------------------------
    def _draw_kamehameha_beam(self, painter: QPainter, prog_w: float, h: float) -> None:
        start_x = 18.0
        cy = h / 2.0

        if prog_w <= start_x:
            pulse = abs(math.sin(self._phase * 0.35)) * 2.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#00e5ff"))
            painter.drawEllipse(QPointF(start_x, cy), 3.5 + pulse, 3.5 + pulse)
            painter.setBrush(QColor("#FFFFFF"))
            painter.drawEllipse(QPointF(start_x, cy), 1.8 + pulse * 0.4, 1.8 + pulse * 0.4)
            return

        beam_path = QPainterPath()
        beam_path.moveTo(start_x, cy - 4.0)

        x = start_x
        while x < prog_w - 4.0:
            step = min(6.0, prog_w - 4.0 - x)
            spike = 1.8 if int(x + self._phase * 1.5) % 10 < 5 else 0.0
            beam_path.lineTo(x + step * 0.5, cy - 4.2 - spike)
            beam_path.lineTo(x + step, cy - 4.0)
            x += step

        beam_path.lineTo(prog_w - 2.0, cy - 4.0)
        beam_path.lineTo(prog_w - 2.0, cy + 4.0)

        x = prog_w - 2.0
        while x > start_x:
            step = min(6.0, x - start_x)
            spike = 1.8 if int(x - self._phase * 1.5) % 10 < 5 else 0.0
            beam_path.lineTo(x - step * 0.5, cy + 4.2 + spike)
            beam_path.lineTo(x - step, cy + 4.0)
            x -= step

        beam_path.closeSubpath()

        plasma_grad = QLinearGradient(start_x, 0, prog_w, 0)
        plasma_grad.setColorAt(0.0, QColor("#00d2d3"))
        plasma_grad.setColorAt(0.7, QColor("#00e5ff"))
        plasma_grad.setColorAt(1.0, QColor("#54a0ff"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillPath(beam_path, plasma_grad)

        core_h = 3.2
        core_rect = QRectF(start_x, cy - core_h / 2.0, prog_w - start_x, core_h)
        painter.fillRect(core_rect, QColor("#FFFFFF"))

        if prog_w > start_x + 4.0:
            bx = prog_w
            head_r = 6.2

            teeth_path = QPainterPath()
            teeth_path.addEllipse(QPointF(bx, cy), head_r, head_r)
            for angle_deg in [135, 160, 180, 200, 225]:
                rad = math.radians(angle_deg)
                flare_r = head_r + 2.5 + math.sin(self._phase * 0.4 + angle_deg) * 1.2
                px = bx + math.cos(rad) * flare_r
                py = cy + math.sin(rad) * flare_r
                teeth_path.lineTo(px, py)

            painter.setBrush(QColor("#00e5ff"))
            painter.drawPath(teeth_path)

            painter.setBrush(QColor("#FFFFFF"))
            painter.drawEllipse(QPointF(bx, cy), 3.4, 3.4)

    def _draw_goku_character(self, painter: QPainter, prog_w: float, h: float, charging: bool = False) -> None:
        self._load_goku_sprites()
        sprite = self._goku_charge_pm if charging or prog_w <= 16.0 else self._goku_fire_pm

        if sprite and not sprite.isNull():
            target_h = int(h) + 2
            target_w = int(sprite.width() * (target_h / float(sprite.height())))
            scaled = sprite.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            y = (int(h) - scaled.height()) // 2
            painter.drawPixmap(0, y, scaled)

    # -------------------------------------------------------------
    # Sonic the Hedgehog (Authentic Sprites & Green Hill)
    # -------------------------------------------------------------
    def _draw_sonic_rings(self, painter: QPainter, start_x: float, end_x: float, h: float) -> None:
        spacing = 18.0
        cy = h / 2.0
        cur_x = end_x
        painter.setPen(QPen(QColor("#b8860b"), 1.0))
        painter.setBrush(QColor("#f1c40f"))

        while cur_x >= start_x:
            spin = abs(math.cos(self._phase * 0.25 + cur_x * 0.1))
            rw = max(1.2, 3.2 * spin)
            painter.drawEllipse(QPointF(cur_x, cy), rw, 3.2)
            cur_x -= spacing

    def _draw_sonic_green_hill(self, painter: QPainter, prog_w: float, h: float) -> None:
        # Green grass top layer
        painter.fillRect(QRectF(0, 0, prog_w, 4.0), QColor("#2ecc71"))
        # Checkered dirt
        dirt_rect = QRectF(0, 4.0, prog_w, h - 4.0)
        painter.fillRect(dirt_rect, QColor("#8a5a2e"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#b07d4f"))
        for cx in range(0, int(prog_w), 8):
            painter.drawRect(QRectF(cx, 4.0, 4.0, 6.0))
            painter.drawRect(QRectF(cx + 4.0, 10.0, 4.0, 6.0))

    def _draw_sonic_runner(self, painter: QPainter, edge_x: float, h: float, spinning: bool = True) -> None:
        self._load_sonic_sprites()
        if spinning and self._sonic_spin_pms:
            frame_idx = int(self._phase * 0.4) % len(self._sonic_spin_pms)
            sprite = self._sonic_spin_pms[frame_idx]
        else:
            sprite = self._sonic_stand_pm

        if sprite and not sprite.isNull():
            target_h = int(h)
            target_w = int(sprite.width() * (target_h / float(sprite.height())))
            scaled = sprite.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            cx = max(0, int(edge_x - target_w + 1))
            cy = (int(h) - scaled.height()) // 2
            painter.drawPixmap(cx, cy, scaled)

    # -------------------------------------------------------------
    # Super Mario (NES Sprites & Coins)
    # -------------------------------------------------------------
    def _draw_mario_coins_ahead(self, painter: QPainter, start_x: float, end_x: float, h: float) -> None:
        self._load_mario_sprites()
        spacing = 22.0
        cur_x = end_x
        cy = h / 2.0

        while cur_x >= start_x:
            spin = abs(math.cos(self._phase * 0.2 + cur_x * 0.1))
            if self._mario_coin_pm and not self._mario_coin_pm.isNull():
                coin_h = 10
                coin_w = max(2, int(coin_h * (self._mario_coin_pm.width() / float(self._mario_coin_pm.height())) * spin))
                scaled = self._mario_coin_pm.scaled(
                    coin_w, coin_h,
                    Qt.AspectRatioMode.IgnoreAspectRatio,
                    Qt.TransformationMode.SmoothTransformation
                )
                painter.drawPixmap(int(cur_x - coin_w / 2), int(cy - coin_h / 2), scaled)
            else:
                painter.setPen(QPen(QColor("#b8860b"), 0.8))
                painter.setBrush(QColor("#f1c40f"))
                painter.drawEllipse(QPointF(cur_x, cy), max(1.2, 3.0 * spin), 4.5)
            cur_x -= spacing

    def _draw_mario_trail(self, painter: QPainter, prog_w: float, h: float) -> None:
        painter.fillRect(QRectF(0, 0, prog_w, h), QColor("#5c94fc"))
        painter.fillRect(QRectF(0, h - 3.5, prog_w, 3.5), QColor("#c0392b"))
        painter.setPen(QPen(QColor("#000000"), 0.6))
        for bx in range(0, int(prog_w), 6):
            painter.drawLine(QPointF(bx, h - 3.5), QPointF(bx, h))

    def _draw_mario_runner(self, painter: QPainter, edge_x: float, h: float) -> None:
        self._load_mario_sprites()
        sprite = self._mario_jump_pm
        bob = math.sin(self._phase * 0.25) * 1.5

        if sprite and not sprite.isNull():
            target_h = int(h) + 1
            target_w = int(sprite.width() * (target_h / float(sprite.height())))
            scaled = sprite.scaled(
                target_w, target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation
            )
            cx = max(0, int(edge_x - target_w + 1))
            cy = int((h - scaled.height()) / 2 + bob)
            painter.drawPixmap(cx, cy, scaled)

    # -------------------------------------------------------------
    # Shinobi Duel (Ninja Clash)
    # -------------------------------------------------------------
    def _draw_shinobi_trail(self, painter: QPainter, prog_w: float, h: float) -> None:
        # Midnight bamboo forest gradient
        grad = QLinearGradient(0, 0, prog_w, 0)
        grad.setColorAt(0.0, QColor("#0d2117"))
        grad.setColorAt(0.5, QColor("#143525"))
        grad.setColorAt(1.0, QColor("#1e4f38"))
        painter.fillRect(QRectF(0, 0, prog_w, h), grad)

        # Bamboo vertical stalks
        painter.setPen(QPen(QColor("#2ed573"), 1.0))
        for bx in range(8, int(prog_w), 16):
            painter.drawLine(QPointF(bx, 0), QPointF(bx, h))
            painter.drawLine(QPointF(bx - 1.5, h * 0.4), QPointF(bx + 1.5, h * 0.4))

    def _draw_shinobi_duel(self, painter: QPainter, edge_x: float, h: float, clashing: bool = True) -> None:
        self._load_shinobi_sprites()

        # Shinobi runner (Attacking or running)
        if clashing and self._shinobi_atk_pms:
            frame_idx = int(self._phase * 0.35) % len(self._shinobi_atk_pms)
            shin_pm = self._shinobi_atk_pms[frame_idx]
        elif self._shinobi_run_pms:
            frame_idx = int(self._phase * 0.3) % len(self._shinobi_run_pms)
            shin_pm = self._shinobi_run_pms[frame_idx]
        else:
            shin_pm = None

        if shin_pm and not shin_pm.isNull():
            target_h = int(h) + 1
            target_w = int(shin_pm.width() * (target_h / float(shin_pm.height())))
            scaled = shin_pm.scaled(target_w, target_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            sx = max(0, int(edge_x - target_w + 1))
            sy = (int(h) - scaled.height()) // 2
            painter.drawPixmap(sx, sy, scaled)

        # Samurai Defender at the clash point
        if clashing and self._samurai_shield_pms:
            sam_idx = int(self._phase * 0.25) % len(self._samurai_shield_pms)
            sam_pm = self._samurai_shield_pms[sam_idx]
            if sam_pm and not sam_pm.isNull():
                target_h = int(h) + 1
                target_w = int(sam_pm.width() * (target_h / float(sam_pm.height())))
                scaled_sam = sam_pm.scaled(target_w, target_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                sam_x = int(edge_x + 2)
                sam_y = (int(h) - scaled_sam.height()) // 2
                painter.drawPixmap(sam_x, sam_y, scaled_sam)

                # Clashing sword sparks
                spark_x = edge_x + 1.0
                spark_y = h / 2.0
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#fff200"))
                painter.drawEllipse(QPointF(spark_x, spark_y), 2.2, 2.2)
                painter.setBrush(QColor("#FFFFFF"))
                painter.drawEllipse(QPointF(spark_x, spark_y), 1.0, 1.0)

    # -------------------------------------------------------------
    # Nyan Cat & Rainbow Stream (No capsule)
    # -------------------------------------------------------------
    def _draw_nyan_rainbow(self, painter: QPainter, prog_w: float, h: float) -> None:
        rainbow_colors = [
            QColor("#ff0000"),
            QColor("#ff9900"),
            QColor("#ffff00"),
            QColor("#33ff00"),
            QColor("#0099ff"),
            QColor("#6633ff"),
        ]
        stripe_h = h / len(rainbow_colors)

        for idx, col in enumerate(rainbow_colors):
            base_y = idx * stripe_h
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(col)

            path = QPainterPath()
            path.moveTo(0, base_y)

            x = 0.0
            while x < prog_w:
                wave = math.sin(self._phase * 0.35 + x * 0.12) * 1.4
                path.lineTo(x, base_y + wave)
                x += 4.0

            path.lineTo(prog_w, base_y + math.sin(self._phase * 0.35 + prog_w * 0.12) * 1.4 + stripe_h)

            while x > 0:
                wave = math.sin(self._phase * 0.35 + x * 0.12) * 1.4
                path.lineTo(x, base_y + wave + stripe_h)
                x -= 4.0

            path.closeSubpath()
            painter.drawPath(path)

    def _draw_nyan_cat_runner(self, painter: QPainter, edge_x: float, h: float) -> None:
        cx = max(10.0, edge_x - 8.0)
        bob = math.sin(self._phase * 0.35 + edge_x * 0.12) * 1.4
        cy = h / 2.0 + bob

        painter.setPen(Qt.PenStyle.NoPen)
        # Pop-Tart Toaster Pastry
        painter.setBrush(QColor("#f8c291"))
        painter.drawRoundedRect(QRectF(cx - 7.0, cy - 4.5, 11.0, 9.0), 1.5, 1.5)
        painter.setBrush(QColor("#ff9ff3"))
        painter.drawRoundedRect(QRectF(cx - 6.0, cy - 3.5, 9.0, 7.0), 1.0, 1.0)

        # Sprinkles
        painter.setBrush(QColor("#e84118"))
        painter.drawRect(QRectF(cx - 4.0, cy - 2.0, 1.0, 1.0))
        painter.drawRect(QRectF(cx + 0.5, cy + 1.0, 1.0, 1.0))
        painter.setBrush(QColor("#00d2d3"))
        painter.drawRect(QRectF(cx - 2.0, cy + 1.0, 1.0, 1.0))

        # Gray Cat Head
        painter.setBrush(QColor("#95afc0"))
        painter.drawRect(QRectF(cx + 2.5, cy - 3.5, 5.5, 5.5))
        ears = QPolygonF([
            QPointF(cx + 2.5, cy - 3.5),
            QPointF(cx + 4.0, cy - 6.0),
            QPointF(cx + 5.5, cy - 3.5),
        ])
        painter.drawPolygon(ears)
        painter.setBrush(QColor("#111116"))
        painter.drawRect(QRectF(cx + 4.0, cy - 2.0, 1.2, 1.2))
        painter.drawRect(QRectF(cx + 6.5, cy - 2.0, 1.2, 1.2))
        painter.setBrush(QColor("#ff4757"))
        painter.drawRect(QRectF(cx + 3.0, cy - 0.5, 1.2, 1.2))

    # -------------------------------------------------------------
    # Mega Man & Mega Buster Plasma Beam (No capsule)
    # -------------------------------------------------------------
    def _draw_megaman_buster_beam(self, painter: QPainter, prog_w: float, h: float) -> None:
        start_x = 16.0
        cy = h / 2.0

        if prog_w <= start_x:
            pulse = abs(math.sin(self._phase * 0.4)) * 2.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#00d2d3"))
            painter.drawEllipse(QPointF(start_x, cy), 3.0 + pulse, 3.0 + pulse)
            return

        plasma_grad = QLinearGradient(start_x, 0, prog_w, 0)
        plasma_grad.setColorAt(0.0, QColor("#0984e3"))
        plasma_grad.setColorAt(0.5, QColor("#00cec9"))
        plasma_grad.setColorAt(1.0, QColor("#ffeaa7"))
        painter.fillRect(QRectF(start_x, cy - 3.5, prog_w - start_x, 7.0), plasma_grad)

        painter.fillRect(QRectF(start_x, cy - 1.5, prog_w - start_x, 3.0), QColor("#FFFFFF"))

        painter.setPen(QPen(QColor("#fff200"), 1.2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for rx in range(int(start_x) + 8, int(prog_w), 16):
            painter.drawEllipse(QPointF(rx, cy), 2.5, 4.5)

    def _draw_megaman_character(self, painter: QPainter, prog_w: float, h: float) -> None:
        gx = 6.0
        cy = h / 2.0

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#0984e3"))
        painter.drawRect(QRectF(gx - 4.0, cy - 6.0, 7.0, 5.0))
        painter.setBrush(QColor("#f5cd79"))
        painter.drawRect(QRectF(gx - 1.5, cy - 3.5, 4.0, 2.8))
        painter.setBrush(QColor("#00cec9"))
        painter.drawRect(QRectF(gx + 2.0, cy - 1.5, 6.0, 3.0))
        painter.setBrush(QColor("#0984e3"))
        painter.drawRect(QRectF(gx - 3.0, cy - 1.0, 5.0, 5.0))

    # -------------------------------------------------------------
    # Pokémon Pokéball Catch
    # -------------------------------------------------------------
    def _draw_pokemon_tall_grass(self, painter: QPainter, start_x: float, end_x: float, h: float) -> None:
        spacing = 16.0
        cur_x = end_x
        painter.setPen(QPen(QColor("#2ecc71"), 1.2))

        while cur_x >= start_x:
            painter.drawLine(QPointF(cur_x, h), QPointF(cur_x - 1.5, h - 5.5))
            painter.drawLine(QPointF(cur_x, h), QPointF(cur_x + 1.5, h - 6.5))
            cur_x -= spacing

    def _draw_pokemon_capture_stream(self, painter: QPainter, prog_w: float, h: float) -> None:
        grad = QLinearGradient(0, 0, prog_w, 0)
        grad.setColorAt(0.0, QColor("#e74c3c"))
        grad.setColorAt(0.5, QColor("#ecf0f1"))
        grad.setColorAt(1.0, QColor("#3498db"))
        painter.fillRect(QRectF(0, h / 2.0 - 1.5, prog_w, 3.0), grad)

    def _draw_pokemon_ball_runner(self, painter: QPainter, edge_x: float, h: float) -> None:
        br = 5.5
        cx = max(br, edge_x - br + 1.0)
        cy = h / 2.0

        painter.save()
        painter.translate(cx, cy)
        angle = (self._phase * 15.0) % 360.0
        painter.rotate(angle)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#e74c3c"))
        painter.drawPie(QRectF(-br, -br, br * 2.0, br * 2.0), 0, 180 * 16)
        painter.setBrush(QColor("#ffffff"))
        painter.drawPie(QRectF(-br, -br, br * 2.0, br * 2.0), 180 * 16, 180 * 16)

        painter.setBrush(QColor("#2c3e50"))
        painter.drawRect(QRectF(-br, -0.8, br * 2.0, 1.6))
        painter.drawEllipse(QPointF(0, 0), 1.8, 1.8)
        painter.setBrush(QColor("#ffffff"))
        painter.drawEllipse(QPointF(0, 0), 0.9, 0.9)

        painter.restore()

    # -------------------------------------------------------------
    # City Drive (Retro Car)
    # -------------------------------------------------------------
    def _draw_city_buildings(self, painter: QPainter, w: float, h: float) -> None:
        building_widths = [12.0, 8.0, 14.0, 10.0, 16.0, 9.0, 13.0]
        building_heights = [7.0, 9.5, 6.0, 10.5, 8.0, 6.5, 10.0]
        total_cycle = sum(building_widths) + len(building_widths) * 2.0

        scroll = (self._phase * 0.6) % total_cycle

        cur_x = -scroll
        idx = 0
        painter.setPen(Qt.PenStyle.NoPen)

        while cur_x < w:
            bw = building_widths[idx % len(building_widths)]
            bh = building_heights[idx % len(building_heights)]

            if cur_x + bw > 0:
                b_rect = QRectF(cur_x, h - bh, bw, bh)
                painter.setBrush(QColor(22, 30, 46, 220))
                painter.drawRect(b_rect)

                win_y = h - bh + 2.0
                while win_y < h - 2.0:
                    win_x = cur_x + 2.5
                    while win_x < cur_x + bw - 2.0:
                        is_lit = (int(win_x * 7 + win_y * 13) % 5 == 0)
                        if is_lit:
                            painter.setBrush(QColor("#fed330"))
                            painter.drawRect(QRectF(win_x, win_y, 1.2, 1.2))
                        win_x += 3.0
                    win_y += 2.5

            cur_x += bw + 2.0
            idx += 1

    def _draw_car_highway(self, painter: QPainter, prog_w: float, h: float) -> None:
        painter.fillRect(QRectF(0, 0, prog_w, h), QColor("#222f3e"))
        dash_len = 6.0
        dash_gap = 4.0
        dash_stride = dash_len + dash_gap
        offset = (self._phase * 0.7) % dash_stride

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#feca57"))
        x = -offset
        while x < prog_w:
            if x + dash_len > 0:
                d_start = max(0.0, x)
                d_w = min(prog_w - d_start, (x + dash_len) - d_start)
                if d_w > 0:
                    painter.drawRect(QRectF(d_start, h / 2.0 - 0.5, d_w, 1.0))
            x += dash_stride

    def _draw_car_runner(self, painter: QPainter, edge_x: float, h: float) -> None:
        """Sleek sports car driving forward to the right with glowing forward headlights."""
        cw = 15.0
        cx = max(cw, edge_x)
        cy = h / 2.0 + 0.5

        painter.setPen(Qt.PenStyle.NoPen)
        # Headlight beam projecting to the right (+x forward)
        beam_poly = QPolygonF([
            QPointF(cx + 0.5, cy - 1.0),
            QPointF(cx + 14.0, cy - 3.5),
            QPointF(cx + 14.0, cy + 3.0),
            QPointF(cx + 0.5, cy + 1.0),
        ])
        beam_grad = QLinearGradient(cx, 0, cx + 14.0, 0)
        beam_grad.setColorAt(0.0, QColor(255, 234, 167, 180))
        beam_grad.setColorAt(1.0, QColor(255, 234, 167, 0))
        painter.setBrush(beam_grad)
        painter.drawPolygon(beam_poly)

        # Aerodynamic Car Body facing right (+x forward)
        car_body = QPolygonF([
            QPointF(cx - cw, cy + 1.0),       # Rear bottom bumper
            QPointF(cx - cw + 2.0, cy - 1.5), # Rear trunk/spoiler
            QPointF(cx - 9.0, cy - 1.5),      # Rear roofline
            QPointF(cx - 7.0, cy - 3.5),      # Cabin rear
            QPointF(cx - 2.5, cy - 3.5),      # Cabin roof
            QPointF(cx - 0.5, cy - 1.0),      # Sloped front hood
            QPointF(cx, cy + 1.0),            # Front bumper (+x)
        ])
        painter.setBrush(QColor("#ee5253"))
        painter.drawPolygon(car_body)

        # Windshield
        windshield = QPolygonF([
            QPointF(cx - 6.8, cy - 3.0),
            QPointF(cx - 3.0, cy - 3.0),
            QPointF(cx - 1.5, cy - 1.2),
            QPointF(cx - 6.0, cy - 1.2),
        ])
        painter.setBrush(QColor("#48dbfb"))
        painter.drawPolygon(windshield)

        # Spinning Wheels
        for wx in [cx - 11.5, cx - 3.0]:
            painter.setBrush(QColor("#1e272e"))
            painter.drawEllipse(QPointF(wx, cy + 1.8), 2.0, 2.0)
            painter.setBrush(QColor("#c8d6e5"))
            painter.drawEllipse(QPointF(wx, cy + 1.8), 0.7, 0.7)

    # -------------------------------------------------------------
    # Jack-o'-Lantern Implementation
    # -------------------------------------------------------------
    def _draw_lantern(self, painter: QPainter, edge_x: float, h: float) -> None:
        lantern_w = 16.0
        lantern_h = 13.0
        cx = max(lantern_w / 2.0, edge_x - lantern_w / 2.0)
        cy = h / 2.0

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ff7518"))
        painter.drawEllipse(QRectF(cx - lantern_w / 2.0, cy - lantern_h / 2.0, lantern_w, lantern_h))

        painter.setBrush(QColor("#4cd137"))
        painter.drawRect(QRectF(cx - 1.0, cy - lantern_h / 2.0 - 2.5, 2.0, 3.0))

        painter.setBrush(QColor("#fff200"))
        painter.drawPolygon(QPolygonF([
            QPointF(cx - 4.0, cy - 1.0),
            QPointF(cx - 2.0, cy - 1.0),
            QPointF(cx - 3.0, cy - 3.0),
        ]))
        painter.drawPolygon(QPolygonF([
            QPointF(cx + 2.0, cy - 1.0),
            QPointF(cx + 4.0, cy - 1.0),
            QPointF(cx + 3.0, cy - 3.0),
        ]))
        painter.drawPolygon(QPolygonF([
            QPointF(cx - 4.0, cy + 2.0),
            QPointF(cx - 2.0, cy + 4.0),
            QPointF(cx, cy + 2.5),
            QPointF(cx + 2.0, cy + 4.0),
            QPointF(cx + 4.0, cy + 2.0),
        ]))

    # -------------------------------------------------------------
    # Christmas Express Train Implementation
    # -------------------------------------------------------------
    def _draw_christmas_express_backdrop(
        self, painter: QPainter, track_path: QPainterPath, w: float, h: float
    ) -> None:
        """Night sky, twinkling stars, parallax snowy pines, rails, and station lantern."""
        painter.save()
        painter.setClipPath(track_path)

        # 1. Midnight winter sky gradient
        sky_grad = QLinearGradient(0, 0, 0, h)
        sky_grad.setColorAt(0.0, QColor("#07101f"))
        sky_grad.setColorAt(0.65, QColor("#10233d"))
        sky_grad.setColorAt(1.0, QColor("#1c3554"))
        painter.fillPath(track_path, sky_grad)

        # 2. Twinkling stars in the upper sky
        painter.setPen(Qt.PenStyle.NoPen)
        star_x = 10.0
        idx = 0
        while star_x < w - 12.0:
            twinkle = 0.45 + 0.55 * math.sin(self._phase * 0.14 + idx * 1.9)
            sy = 2.0 + ((idx * 17) % 5) * 0.9
            alpha = int(95 + twinkle * 150)
            col = QColor(255, 245, 200, alpha) if idx % 3 == 0 else QColor(210, 232, 255, alpha)
            painter.setBrush(col)
            r_star = 0.65 + (0.35 if idx % 4 == 0 else 0.0)
            painter.drawEllipse(QPointF(star_x, sy), r_star, r_star)
            star_x += 17.0 + (idx % 3) * 6.0
            idx += 1

        rail_y = h - 2.2

        # 3. Distant pine silhouette layer (slow parallax)
        far_step = 18.0
        far_scroll = (self._phase * 0.22) % far_step
        tx = -far_scroll
        t_idx = 0
        while tx < w + far_step:
            th = 5.5 + (t_idx % 3) * 1.4
            tw = 6.0
            tree = QPolygonF([
                QPointF(tx, rail_y),
                QPointF(tx + tw * 0.5, rail_y - th),
                QPointF(tx + tw, rail_y),
            ])
            painter.setBrush(QColor(15, 36, 56, 210))
            painter.drawPolygon(tree)
            tx += far_step
            t_idx += 1

        # 4. Foreground snow-capped pine trees (faster parallax)
        near_step = 26.0
        near_scroll = (self._phase * 0.55) % near_step
        tx = -near_scroll + 5.0
        t_idx = 0
        while tx < w + near_step:
            th = 7.5 + (t_idx % 3) * 1.3
            tw = 7.6
            # Dark evergreen body
            tree = QPolygonF([
                QPointF(tx, rail_y),
                QPointF(tx + tw * 0.5, rail_y - th),
                QPointF(tx + tw, rail_y),
            ])
            painter.setBrush(QColor("#143b2d"))
            painter.drawPolygon(tree)

            # Snow cap on upper third of tree
            snow_cap = QPolygonF([
                QPointF(tx + tw * 0.26, rail_y - th * 0.52),
                QPointF(tx + tw * 0.5, rail_y - th),
                QPointF(tx + tw * 0.74, rail_y - th * 0.52),
            ])
            painter.setBrush(QColor(235, 246, 255, 220))
            painter.drawPolygon(snow_cap)

            # Occasional decorated Christmas tree with twinkling ornaments
            if t_idx % 3 == 1:
                orb_colors = (QColor("#ff5252"), QColor("#ffd740"), QColor("#40c4ff"))
                for oi, (ox, oy) in enumerate(((0.5, 0.85), (0.38, 0.42), (0.62, 0.28))):
                    pulse = 0.6 + 0.4 * math.sin(self._phase * 0.22 + t_idx + oi * 2.1)
                    c = QColor(orb_colors[oi])
                    c.setAlpha(int(150 + pulse * 105))
                    painter.setBrush(c)
                    painter.drawEllipse(
                        QPointF(tx + tw * ox, rail_y - th * oy), 0.75, 0.75
                    )

            tx += near_step
            t_idx += 1

        # 5. Snowy ground + railway ties + steel rail
        painter.setBrush(QColor(225, 238, 250, 215))
        painter.drawRect(QRectF(0.0, rail_y, w, h - rail_y))

        # Scrolling wooden sleepers (ties)
        tie_step = 7.0
        tie_scroll = (self._phase * 0.9) % tie_step
        painter.setBrush(QColor("#4e342e"))
        x_tie = -tie_scroll
        while x_tie < w:
            painter.drawRect(QRectF(x_tie, rail_y + 0.5, 2.5, 1.4))
            x_tie += tie_step

        # Top steel rail gleam
        painter.setPen(QPen(QColor("#b0bec5"), 0.9))
        painter.drawLine(QPointF(0.0, rail_y), QPointF(w, rail_y))

        # 6. Destination North Pole lantern at the right end
        lan_x = w - 7.5
        lan_y = rail_y - 6.5
        painter.setPen(QPen(QColor("#b71c1c"), 1.2))
        painter.drawLine(QPointF(lan_x, rail_y), QPointF(lan_x, lan_y))

        # Soft warm lantern halo
        glow_pulse = 0.85 + 0.15 * math.sin(self._phase * 0.16)
        lantern_glow = QRadialGradient(lan_x, lan_y, 7.5 * glow_pulse)
        lantern_glow.setColorAt(0.0, QColor(255, 224, 130, 175))
        lantern_glow.setColorAt(0.5, QColor(255, 183, 77, 65))
        lantern_glow.setColorAt(1.0, QColor(255, 183, 77, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(lantern_glow)
        painter.drawEllipse(QPointF(lan_x, lan_y), 7.5, 7.5)

        painter.setBrush(QColor("#fff59d"))
        painter.drawEllipse(QPointF(lan_x, lan_y), 1.4, 1.4)

        painter.restore()

    def _draw_christmas_express_train(
        self,
        painter: QPainter,
        track_path: QPainterPath,
        nose_x: float,
        w: float,
        h: float,
        idling: bool = False,
    ) -> None:
        """Draw headlight beam, connected coaches/gift cars, steam locomotive, and steam."""
        painter.save()
        painter.setClipPath(track_path)

        rail_y = h - 2.2
        speed = 0.0 if idling else 1.0
        clack = math.sin(self._phase * 0.65) * 0.35 * speed

        # 1. Warm golden headlight beam projecting ahead into the snow
        beam_len = 34.0
        lamp_x = nose_x - 1.5
        lamp_y = rail_y - 5.2 + clack
        beam_poly = QPolygonF([
            QPointF(lamp_x, lamp_y - 0.8),
            QPointF(lamp_x + beam_len, lamp_y - 5.5),
            QPointF(lamp_x + beam_len, rail_y + 0.5),
            QPointF(lamp_x, lamp_y + 1.0),
        ])
        beam_grad = QLinearGradient(lamp_x, 0.0, lamp_x + beam_len, 0.0)
        beam_grad.setColorAt(0.0, QColor(255, 241, 168, 175))
        beam_grad.setColorAt(0.45, QColor(255, 224, 130, 75))
        beam_grad.setColorAt(1.0, QColor(255, 224, 130, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(beam_grad)
        painter.drawPolygon(beam_poly)

        # 2. Trailing Coaches (progress fill)
        loco_w = 22.0
        loco_rear = nose_x - loco_w
        car_w = 20.0
        car_gap = 2.5
        car_right = loco_rear - car_gap
        car_idx = 0

        if not idling:
            while car_right > -car_w:
                car_left = car_right - car_w
                car_bob = math.sin(self._phase * 0.65 - (car_idx + 1) * 0.9) * 0.3
                self._draw_train_coupler(painter, car_right, car_right + car_gap, rail_y - 2.5 + car_bob)

                if car_idx % 3 == 1:
                    self._draw_gift_flatcar(painter, car_left, car_w, rail_y, car_bob, car_idx)
                else:
                    self._draw_passenger_coach(painter, car_left, car_w, rail_y, car_bob, car_idx)

                car_right = car_left - car_gap
                car_idx += 1

        # 3. Steam Locomotive at progress head
        self._draw_steam_locomotive(painter, nose_x, loco_w, rail_y, clack, idling)

        painter.restore()

    def _draw_train_coupler(self, painter: QPainter, x1: float, x2: float, y: float) -> None:
        painter.setPen(QPen(QColor("#ffd54f"), 1.1))
        painter.drawLine(QPointF(x1, y), QPointF(x2, y))
        painter.setPen(Qt.PenStyle.NoPen)

    def _draw_passenger_coach(
        self, painter: QPainter, x: float, cw: float, rail_y: float, bob: float, idx: int
    ) -> None:
        top_y = rail_y - 8.6 + bob
        body_h = 6.8

        # Subtle warm underglow on the snowy track below the coach
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 200, 90, 38))
        painter.drawRect(QRectF(x + 1.0, rail_y - 0.5, cw - 2.0, 2.0))

        # Crimson coach body with vertical shading
        body_grad = QLinearGradient(0, top_y, 0, top_y + body_h)
        body_grad.setColorAt(0.0, QColor("#d32f2f"))
        body_grad.setColorAt(1.0, QColor("#8e1116"))
        painter.setBrush(body_grad)
        painter.drawRoundedRect(QRectF(x, top_y, cw, body_h), 1.2, 1.2)

        # Gold lower trim stripe
        painter.setBrush(QColor("#ffd54f"))
        painter.drawRect(QRectF(x + 0.5, top_y + body_h - 1.5, cw - 1.0, 0.9))

        # Warm glowing passenger windows (3 per coach)
        for wi in range(3):
            wx = x + 2.3 + wi * 5.6
            wy = top_y + 1.5
            flicker = 235 + int(20 * math.sin(self._phase * 0.25 + idx * 1.7 + wi))
            painter.setBrush(QColor(255, flicker, 130, 245))
            painter.drawRoundedRect(QRectF(wx, wy, 4.0, 3.0), 0.7, 0.7)
            painter.setBrush(QColor(255, 252, 220, 210))
            painter.drawRect(QRectF(wx + 0.8, wy + 0.5, 2.4, 1.5))

        # Snow-frosted roof
        painter.setBrush(QColor("#e8f4ff"))
        painter.drawRoundedRect(QRectF(x - 0.6, top_y - 1.3, cw + 1.2, 1.5), 0.8, 0.8)

        # Twinkling fairy lights along the roofline
        bulb_colors = (QColor("#ffd740"), QColor("#69f0ae"), QColor("#ff5252"), QColor("#40c4ff"))
        for bi in range(4):
            bx = x + 2.2 + bi * 5.0
            c = QColor(bulb_colors[(bi + idx) % len(bulb_colors)])
            pulse = 0.55 + 0.45 * math.sin(self._phase * 0.28 + bi * 1.6 + idx)
            c.setAlpha(int(140 + pulse * 115))
            painter.setBrush(c)
            painter.drawEllipse(QPointF(bx, top_y + 0.2), 0.75, 0.75)

        # Wheels
        self._draw_train_wheel(painter, x + 4.0, rail_y - 1.3, 1.35)
        self._draw_train_wheel(painter, x + cw - 4.0, rail_y - 1.3, 1.35)

    def _draw_gift_flatcar(
        self, painter: QPainter, x: float, cw: float, rail_y: float, bob: float, idx: int
    ) -> None:
        bed_y = rail_y - 3.6 + bob
        painter.setPen(Qt.PenStyle.NoPen)

        # Forest-green flatbed chassis with gold rail
        painter.setBrush(QColor("#1b5e20"))
        painter.drawRoundedRect(QRectF(x, bed_y, cw, 2.1), 0.6, 0.6)
        painter.setBrush(QColor("#ffd54f"))
        painter.drawRect(QRectF(x + 0.5, bed_y + 0.4, cw - 1.0, 0.6))

        # Stacked Christmas presents with ribbons
        gifts = [
            (x + 2.0, bed_y - 4.2, 4.6, 4.2, "#e53935", "#ffd54f"),
            (x + 7.2, bed_y - 5.2, 5.2, 5.2, "#2e7d32", "#ff5252"),
            (x + 13.0, bed_y - 3.8, 4.8, 3.8, "#1e88e5", "#fff59d"),
            (x + 5.2, bed_y - 7.3, 3.8, 3.1, "#fbc02d", "#d32f2f"),
        ]
        for gx, gy, gw, gh, box_col, rib_col in gifts:
            painter.setBrush(QColor(box_col))
            painter.drawRoundedRect(QRectF(gx, gy, gw, gh), 0.5, 0.5)
            painter.setBrush(QColor(rib_col))
            painter.drawRect(QRectF(gx + gw * 0.5 - 0.4, gy, 0.8, gh))
            painter.drawRect(QRectF(gx, gy + gh * 0.5 - 0.35, gw, 0.7))

        # Wheels
        self._draw_train_wheel(painter, x + 4.0, rail_y - 1.3, 1.35)
        self._draw_train_wheel(painter, x + cw - 4.0, rail_y - 1.3, 1.35)

    def _draw_steam_locomotive(
        self,
        painter: QPainter,
        nose_x: float,
        lw: float,
        rail_y: float,
        bob: float,
        idling: bool,
    ) -> None:
        rear_x = nose_x - lw
        painter.setPen(Qt.PenStyle.NoPen)

        # 1. Animated rising & drifting steam puffs from smokestack
        stack_x = nose_x - 5.5
        stack_top_y = rail_y - 10.6 + bob
        for i in range(5):
            life = ((self._phase * (0.045 if not idling else 0.03) + i * 0.2) % 1.0)
            px = stack_x - life * (22.0 if not idling else 8.0)
            py = stack_top_y - 0.8 - life * 2.6 + math.sin(life * 5.0 + i) * 0.6
            pr = 1.3 + life * 2.4
            alpha = int((1.0 - life) * (1.0 - life) * 205)
            painter.setBrush(QColor(240, 248, 255, alpha))
            painter.drawEllipse(QPointF(px, py), pr, pr * 0.82)

        # 2. Cowcatcher (brass wedge at front)
        cowcatcher = QPolygonF([
            QPointF(nose_x - 2.5, rail_y - 1.0 + bob),
            QPointF(nose_x + 1.2, rail_y - 0.6 + bob),
            QPointF(nose_x - 2.5, rail_y - 3.6 + bob),
        ])
        painter.setBrush(QColor("#ffd54f"))
        painter.drawPolygon(cowcatcher)

        # 3. Smokestack (flared black chimney + gold rim)
        stack = QPolygonF([
            QPointF(stack_x - 1.1, rail_y - 7.5 + bob),
            QPointF(stack_x + 1.1, rail_y - 7.5 + bob),
            QPointF(stack_x + 1.8, stack_top_y),
            QPointF(stack_x - 1.8, stack_top_y),
        ])
        painter.setBrush(QColor("#212121"))
        painter.drawPolygon(stack)
        painter.setBrush(QColor("#ffd54f"))
        painter.drawRect(QRectF(stack_x - 1.9, stack_top_y, 3.8, 0.8))

        # Steam dome behind stack
        painter.setBrush(QColor("#ffd54f"))
        painter.drawEllipse(QPointF(nose_x - 10.5, rail_y - 7.6 + bob), 1.6, 1.4)

        # 4. Boiler body (crimson with glossy top highlight)
        boiler_rect = QRectF(rear_x + 7.5, rail_y - 7.8 + bob, lw - 9.5, 5.2)
        boiler_grad = QLinearGradient(0, boiler_rect.top(), 0, boiler_rect.bottom())
        boiler_grad.setColorAt(0.0, QColor("#ef5350"))
        boiler_grad.setColorAt(0.45, QColor("#c62828"))
        boiler_grad.setColorAt(1.0, QColor("#7f0000"))
        painter.setBrush(boiler_grad)
        painter.drawRoundedRect(boiler_rect, 1.5, 1.5)

        # Black smokebox nose + brass boiler bands
        painter.setBrush(QColor("#263238"))
        painter.drawRoundedRect(QRectF(nose_x - 4.8, rail_y - 7.8 + bob, 3.0, 5.2), 1.0, 1.0)
        painter.setBrush(QColor("#ffd54f"))
        painter.drawRect(QRectF(nose_x - 5.2, rail_y - 7.8 + bob, 0.7, 5.2))
        painter.drawRect(QRectF(nose_x - 9.2, rail_y - 7.8 + bob, 0.7, 5.2))

        # Tiny Christmas wreath with red bow on the boiler side
        painter.setPen(QPen(QColor("#2e7d32"), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(nose_x - 7.2, rail_y - 5.2 + bob), 1.3, 1.3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ff1744"))
        painter.drawEllipse(QPointF(nose_x - 7.2, rail_y - 3.9 + bob), 0.65, 0.65)

        # 5. Engineer Cab (rear of locomotive)
        cab_rect = QRectF(rear_x, rail_y - 9.6 + bob, 8.2, 7.2)
        painter.setBrush(QColor("#b71c1c"))
        painter.drawRoundedRect(cab_rect, 1.0, 1.0)
        # Warm glowing cab window
        painter.setBrush(QColor("#ffe082"))
        painter.drawRoundedRect(QRectF(rear_x + 1.8, rail_y - 8.1 + bob, 4.4, 3.1), 0.7, 0.7)
        # Snow-topped cab roof
        painter.setBrush(QColor("#e8f4ff"))
        painter.drawRoundedRect(QRectF(rear_x - 0.8, rail_y - 10.6 + bob, 9.8, 1.3), 0.6, 0.6)

        # 6. Chassis + Glowing Front Headlamp
        painter.setBrush(QColor("#212121"))
        painter.drawRect(QRectF(rear_x + 0.5, rail_y - 2.9 + bob, lw - 2.5, 1.4))
        painter.setBrush(QColor("#fff9c4"))
        painter.drawEllipse(QPointF(nose_x - 1.6, rail_y - 5.5 + bob), 1.25, 1.25)

        # 7. Drive Wheels + Orbiting Brass Connecting Rod
        w1_x = rear_x + 3.8
        w2_x = rear_x + 9.2
        w3_x = nose_x - 5.2
        self._draw_train_wheel(painter, w1_x, rail_y - 1.7, 1.85, crimson=True)
        self._draw_train_wheel(painter, w2_x, rail_y - 1.7, 1.85, crimson=True)
        self._draw_train_wheel(painter, w3_x, rail_y - 1.2, 1.25, crimson=False)

        angle = 0.0 if idling else self._phase * 0.42
        rod_dx = math.cos(angle) * 0.9
        rod_dy = math.sin(angle) * 0.9
        painter.setPen(QPen(QColor("#ffd54f"), 0.95, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawLine(
            QPointF(w1_x + rod_dx, rail_y - 1.7 + rod_dy),
            QPointF(w2_x + rod_dx, rail_y - 1.7 + rod_dy),
        )
        painter.setPen(Qt.PenStyle.NoPen)

    def _draw_train_wheel(
        self, painter: QPainter, cx: float, cy: float, radius: float, crimson: bool = False
    ) -> None:
        painter.setPen(QPen(QColor("#cfd8dc"), 0.65))
        painter.setBrush(QColor("#b71c1c") if crimson else QColor("#263238"))
        painter.drawEllipse(QPointF(cx, cy), radius, radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffd54f"))
        painter.drawEllipse(QPointF(cx, cy), radius * 0.35, radius * 0.35)

    def _draw_christmas_express_foreground(
        self, painter: QPainter, track_path: QPainterPath, w: float, h: float
    ) -> None:
        """Foreground drifting snowfall across the entire bar + crisp capsule border."""
        painter.save()
        painter.setClipPath(track_path)
        painter.setPen(Qt.PenStyle.NoPen)

        # Two-depth diagonal snowfall (drifting left to match train velocity)
        for layer in range(2):
            count = max(12, int(w / (24.0 if layer == 0 else 36.0)))
            speed_x = 0.55 if layer == 0 else 1.05
            speed_y = 0.22 if layer == 0 else 0.42
            rad = 0.7 if layer == 0 else 1.15
            alpha = 135 if layer == 0 else 215
            painter.setBrush(QColor(255, 255, 255, alpha))

            for i in range(count):
                fx = ((i * 53.7 + layer * 19.3) - self._phase * speed_x) % (w + 6.0) - 3.0
                fy = ((i * 29.1 + layer * 7.7) + self._phase * speed_y) % (h + 4.0) - 2.0
                painter.drawEllipse(QPointF(fx, fy), rad, rad)

        painter.restore()

        # Clean frosty-gold capsule outline drawn on top
        painter.setPen(QPen(QColor(255, 213, 79, 85), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(track_path)
