#!/usr/bin/env python3
"""Headless Qt behavioral checks for dashboard UpdateItemWidget and RecentActivityItemWidget.

Run with:
    QT_QPA_PLATFORM=offscreen python3 scripts/test_dashboard_widgets.py
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

from PyQt6.QtCore import QPoint, QSize  # noqa: E402
from PyQt6.QtGui import QColor, QImage, QPainter, QPixmap  # noqa: E402
from PyQt6.QtWidgets import QApplication, QLabel  # noqa: E402

from ui.dialogs.library.widgets import (  # noqa: E402
    CARD_ART_HEIGHT,
    CARD_HEIGHT,
    CARD_MIN_WIDTH,
    GameItemWidget,
)
from ui.widgets.active_game_card import ActiveGameCard  # noqa: E402
from ui.widgets.artwork_fade import build_faded_artwork  # noqa: E402
from ui.widgets.recent_activity_item import ROW_HEIGHT as HISTORY_ROW_HEIGHT  # noqa: E402
from ui.widgets.recent_activity_item import RecentActivityItemWidget  # noqa: E402
from ui.widgets.updates_panel import ROW_HEIGHT as UPDATE_ROW_HEIGHT  # noqa: E402
from ui.widgets.updates_panel import (  # noqa: E402
    TEXT_LEFT_INSET,
    TILE_INSET,
    TILE_RESERVE,
    TILE_SIZE,
    UpdateItemWidget,
    _build_faded_artwork,
)


_APP = None


def _ensure_app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(["test_dashboard_widgets"])
    return _APP


def _make_sample_pixmap(width=460, height=215) -> QPixmap:
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    painter = QPainter(img)
    painter.fillRect(0, 0, width // 2, height, QColor(230, 60, 140))
    painter.fillRect(width // 2, 0, width - width // 2, height, QColor(250, 210, 40))
    painter.end()
    return QPixmap.fromImage(img)


class TestBuildFadedArtwork(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_app()

    def test_smooth_s_curve_alpha_profile_has_no_hard_seam(self):
        src = _make_sample_pixmap(460, 215)
        target_size = QSize(260, 38)
        faded = _build_faded_artwork(src, target_size)
        self.assertEqual(faded.size(), target_size)

        img = faded.toImage()
        mid_y = target_size.height() // 2
        alphas = [QColor(img.pixelColor(x, mid_y)).alpha() for x in range(0, target_size.width(), 10)]

        # Left edge fades completely to transparent so there is never a hard cutoff
        self.assertEqual(QColor(img.pixelColor(0, mid_y)).alpha(), 0)
        # Middle stays partial and monotonically non-decreasing across the fade zone
        self.assertLess(alphas[1], alphas[len(alphas) // 2])
        self.assertLess(alphas[len(alphas) // 2], alphas[-1])
        # Right edge reaches high alpha but preserves smooth step deltas (no jump > 45 per 10px)
        self.assertGreaterEqual(alphas[-1], 220)
        max_step = max(alphas[i + 1] - alphas[i] for i in range(len(alphas) - 1))
        self.assertLessEqual(max_step, 45)

    def test_empty_or_null_pixmap_returns_null(self):
        self.assertTrue(_build_faded_artwork(None, QSize(100, 38)).isNull())
        self.assertTrue(_build_faded_artwork(QPixmap(), QSize(100, 38)).isNull())
        self.assertTrue(_build_faded_artwork(_make_sample_pixmap(), QSize(0, 38)).isNull())

    def test_fade_out_right_and_left_corner_rounding(self):
        src = _make_sample_pixmap(460, 215)
        faded = build_faded_artwork(
            src,
            QSize(260, 128),
            direction="fade_out_right",
            fade_start=0.28,
            fade_end=0.98,
            start_alpha=255,
            end_alpha=0,
            edge_alpha=215,
            edge_span=0.12,
            corner_radius=11.0,
            round_corners="left",
        )
        self.assertEqual(faded.size(), QSize(260, 128))
        img = faded.toImage()
        # Top-left corner (0, 0) clipped cleanly by 11px radius while inner solid region is opaque
        self.assertEqual(QColor(img.pixelColor(0, 0)).alpha(), 0)
        self.assertGreaterEqual(QColor(img.pixelColor(30, 64)).alpha(), 250)
        # Right edge fades out completely with smooth monotonic steps
        alphas = [QColor(img.pixelColor(x, 64)).alpha() for x in range(70, 260, 15)]
        self.assertEqual(QColor(img.pixelColor(258, 64)).alpha(), 0)
        self.assertGreater(alphas[0], alphas[len(alphas) // 2])
        self.assertGreater(alphas[len(alphas) // 2], alphas[-1])


class TestActiveGameCard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_app()

    def test_adapts_measurements_between_wide_single_game_and_compact_queue_modes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        art_path = Path(tmp.name) / "55555.jpg"
        _make_sample_pixmap().save(str(art_path), "JPG")

        with mock.patch("utils.image_fetcher.ImageFetcher.get_cache_path", return_value=art_path):
            card = ActiveGameCard()
            card.set_game("55555", "Single Game Test", "#8AB4F8")

            # Wide single-game layout (~780px)
            card.resize(780, 120)
            card.show()
            _ensure_app().processEvents()
            card.grab()
            self.assertEqual(card._cached_fade_mode, "wide")
            self.assertIsNotNone(card._scaled_pixmap)
            wide_art_w = card._scaled_pixmap.width()
            self.assertGreaterEqual(wide_art_w, 440)  # ~58% of 780

            # Resize into compact queue side-by-side layout (~380px)
            card.resize(380, 120)
            _ensure_app().processEvents()
            card.grab()
            self.assertEqual(card._cached_fade_mode, "compact")
            self.assertIsNotNone(card._scaled_pixmap)
            compact_art_w = card._scaled_pixmap.width()
            self.assertGreaterEqual(compact_art_w, 250)  # ~68% of 380
            self.assertLess(compact_art_w, wide_art_w)
            card.close()

    def test_async_fetch_populates_uncached_artwork(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing_path = Path(tmp.name) / "missing.jpg"

        sample_path = Path(tmp.name) / "sample.png"
        self.assertTrue(_make_sample_pixmap().save(str(sample_path), "PNG"))
        raw_bytes = sample_path.read_bytes()

        class FakeFetcher:
            @staticmethod
            def get_cache_path(_appid):
                return missing_path

            @staticmethod
            def get_header_image_url(appid):
                return f"https://example.invalid/{appid}/header.jpg"

            def __init__(self, url, parent=None):
                self.url = url
                self._callbacks = []
                self.finished = mock.MagicMock()
                self.finished.connect.side_effect = self._callbacks.append

            def start(self):
                for cb in self._callbacks:
                    cb(raw_bytes)

        with mock.patch("utils.image_fetcher.ImageFetcher", FakeFetcher):
            card = ActiveGameCard()
            card.set_game("77777", "Uncached Game", "#8AB4F8")
            self.assertIsNotNone(card.pixmap)
            self.assertFalse(card.pixmap.isNull())


class TestGameLibraryLeftThumbnail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_app()

    def test_responsive_card_art_fills_rounded_banner_and_grayscale_steam(self):
        pm = _make_sample_pixmap(460, 215)
        with mock.patch("utils.dlc_helpers.is_dlc_only_mode", return_value=False):
            # Lay the card out shown at realistic grid widths: the art
            # banner spans the card width at the shared banner height
            # (an unshown widget only reports its default size).
            for width in (CARD_MIN_WIDTH, CARD_MIN_WIDTH + 128):
                card = GameItemWidget(
                    {"appid": "88888", "game_name": "Library Game", "is_steam_tab": False},
                    "12.3 GB",
                    "#8AB4F8",
                    "#121214",
                    applist_2_0_enabled=True,
                )
                card.setFixedSize(width, CARD_HEIGHT)
                card.show()
                _ensure_app().processEvents()
                self.assertEqual(
                    card.image_label.size(), QSize(width, CARD_ART_HEIGHT)
                )
                card.set_image(pm)
                _ensure_app().processEvents()
                art = card.image_label.pixmap()
                self.assertIsNotNone(art)
                self.assertEqual(art.size(), QSize(width, CARD_ART_HEIGHT))
                img = art.toImage()
                mid_y = CARD_ART_HEIGHT // 2
                # Rounded clipping on all four corners of the banner.
                for x, y in (
                    (0, 0),
                    (width - 1, 0),
                    (0, CARD_ART_HEIGHT - 1),
                    (width - 1, CARD_ART_HEIGHT - 1),
                ):
                    self.assertEqual(
                        QColor(img.pixelColor(x, y)).alpha(), 0, (x, y)
                    )
                # Cover-crop fills the banner (no fade, no letterbox): the
                # interior is fully opaque, including near the bottom edge,
                # and both sample halves survive scaling.
                left = QColor(img.pixelColor(width // 4, mid_y))
                right = QColor(img.pixelColor(3 * width // 4, mid_y))
                self.assertEqual(left.alpha(), 255)
                self.assertEqual(right.alpha(), 255)
                self.assertGreater(left.red(), 150)
                self.assertGreater(left.blue(), 80)
                self.assertLess(left.green(), 120)
                self.assertGreater(right.red(), 180)
                self.assertGreater(right.green(), 150)
                self.assertLess(right.blue(), 120)
                self.assertEqual(
                    QColor(
                        img.pixelColor(width // 4, CARD_ART_HEIGHT - 6)
                    ).alpha(),
                    255,
                )
                card.close()

            # Steam catalogue (non-DLC) keeps the same banner geometry in
            # grayscale.
            steam_card = GameItemWidget(
                {"appid": "88889", "game_name": "Catalogue Game", "is_steam_tab": True},
                "5.0 GB",
                "#8AB4F8",
                "#121214",
                applist_2_0_enabled=True,
            )
            steam_card.setFixedSize(CARD_MIN_WIDTH, CARD_HEIGHT)
            steam_card.show()
            _ensure_app().processEvents()
            self.assertEqual(
                steam_card.image_label.size(),
                QSize(CARD_MIN_WIDTH, CARD_ART_HEIGHT),
            )
            steam_card.set_image(pm)
            _ensure_app().processEvents()
            sg_art = steam_card.image_label.pixmap()
            self.assertIsNotNone(sg_art)
            self.assertEqual(
                sg_art.size(), QSize(CARD_MIN_WIDTH, CARD_ART_HEIGHT)
            )
            sg_img = sg_art.toImage()
            px = sg_img.pixelColor(
                CARD_MIN_WIDTH // 4, CARD_ART_HEIGHT // 2
            )
            self.assertEqual(px.alpha(), 255)
            self.assertLessEqual(abs(px.red() - px.green()), 2)
            self.assertLessEqual(abs(px.red() - px.blue()), 2)
            self.assertEqual(QColor(sg_img.pixelColor(0, 0)).alpha(), 0)
            steam_card.close()


class TestUpdateItemWidget(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_app()

    def test_row_height_matches_history_rows(self):
        self.assertEqual(UPDATE_ROW_HEIGHT, HISTORY_ROW_HEIGHT)

    def test_paints_lead_artwork_tile_and_clears_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        art_path = Path(tmp.name) / "12345.jpg"
        _make_sample_pixmap().save(str(art_path), "JPG")

        with mock.patch("utils.image_fetcher.ImageFetcher.get_cache_path", return_value=art_path):
            w = UpdateItemWidget("12345", "Enter the Chronosphere", "#8AB4F8")
            w.resize(400, UPDATE_ROW_HEIGHT)
            w.show()
            _ensure_app().processEvents()

            pm = w.grab()
            img = pm.toImage()
            tile_y = (UPDATE_ROW_HEIGHT - TILE_SIZE) // 2
            mid_y = tile_y + TILE_SIZE // 2
            # No leading tile when right-edge artwork paints: the tile
            # slot shows plain row canvas, matching the pixel above it.
            self.assertIsNone(w._scaled_pixmap)
            tile_px = img.pixelColor(QPoint(TILE_INSET + TILE_SIZE - 6, mid_y))
            canvas_px = img.pixelColor(QPoint(TILE_INSET + 2, tile_y - 2))
            self.assertEqual(tile_px, canvas_px)
            # Right-edge art replaces the leading tile: text starts at the
            # plain inset instead of reserving the (unpainted) tile slot.
            self.assertEqual(w._row_layout.contentsMargins().left(), TEXT_LEFT_INSET)
            self.assertEqual(getattr(w.lbl, "full_text", w.lbl.text()), "Enter the Chronosphere")
            self.assertEqual(w.sub_lbl.text(), "Update available")

            w.close()

    def test_pastel_initial_tile_when_no_cached_artwork(self):
        from utils.image_fetcher import ImageFetcher

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing_art = Path(tmp.name) / "missing.jpg"
        with mock.patch("utils.image_fetcher.ImageFetcher.get_cache_path", return_value=missing_art), \
                mock.patch.object(ImageFetcher, "start", lambda self: None):
            w = UpdateItemWidget("12345", "Spacewar", "#8AB4F8")
            w.resize(400, UPDATE_ROW_HEIGHT)
            w.show()
            _ensure_app().processEvents()

            self.assertTrue(w.pixmap is None or w.pixmap.isNull())
            # Accent pastel (lightened accent) with readable ink.
            self.assertGreater(w._tile_bg.red(), 180)
            self.assertGreaterEqual(w._tile_bg.blue(), w._tile_bg.red())
            pm = w.grab()
            img = pm.toImage()
            tile_y = (UPDATE_ROW_HEIGHT - TILE_SIZE) // 2
            tile_px = img.pixelColor(QPoint(TILE_INSET + 4, tile_y + 4))
            self.assertGreater(tile_px.red(), 180)
            self.assertGreater(tile_px.green(), 180)
            # No artwork: the leading tile slot is reserved.
            self.assertEqual(w._row_layout.contentsMargins().left(), TILE_RESERVE)
            # Late artwork flips the row to the right-edge art layout.
            w.pixmap = _make_sample_pixmap()
            w._apply_thumbnail_reservation()
            self.assertEqual(w._row_layout.contentsMargins().left(), TEXT_LEFT_INSET)
            w.close()

    def test_badge_and_action_button_present_and_clickable(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        art_path = Path(tmp.name) / "99999.jpg"
        _make_sample_pixmap().save(str(art_path), "JPG")

        clicked = []
        with mock.patch("utils.image_fetcher.ImageFetcher.get_cache_path", return_value=art_path):
            w = UpdateItemWidget(
                "99999",
                "AT0-M Game",
                "#CE93D8",
                badge_text="AT0-M",
                action_text="Sync Keys",
                action_callback=clicked.append,
            )
            w.resize(400, 38)
            self.assertIsNotNone(w.badge)
            self.assertEqual(w.badge.text(), "AT0-M")
            self.assertIsNotNone(w.action_btn)
            # Smooth filled pill, not an accent fill or a rough outline:
            # same-width transparent borders, accent only on focus.
            sheet = w.action_btn.styleSheet()
            self.assertIn("border-radius: 13px", sheet)
            self.assertIn("border: 1px solid transparent", sheet)
            self.assertIn("QPushButton:focus", sheet)
            self.assertIn("outline: none", sheet)
            self.assertNotIn("2px solid", sheet)
            self.assertNotIn("background-color: #CE93D8", sheet)
            # Fills are opaque canvas tints (bright right-edge art must not
            # bleed through the pill/badge text).
            self.assertNotIn("rgba(", sheet)
            badge_sheet = w.badge.styleSheet()
            self.assertNotIn("rgba(", badge_sheet)
            self.assertRegex(badge_sheet, r"background:\s*#[0-9a-fA-F]{6}")
            w.action_btn.click()
            self.assertEqual(clicked, ["99999"])


class TestRecentActivityItemWidget(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_app()

    def _rich_text(self, entry: dict) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        missing_art = Path(tmp.name) / "missing.jpg"
        with mock.patch("utils.image_fetcher.ImageFetcher.get_cache_path", return_value=missing_art):
            w = RecentActivityItemWidget(entry, "#8AB4F8")
            # Lay out at dashboard width so elided labels show full text.
            w.resize(520, HISTORY_ROW_HEIGHT)
            w.show()
            _ensure_app().processEvents()
            labels = w.findChildren(QLabel)

            def _label_text(lbl):
                return getattr(lbl, "full_text", lbl.text())

            text = "\n".join(_label_text(lbl) for lbl in labels)
            w.close()
            return text

    def test_hides_ach_and_drm_line_only_when_both_are_skipped(self):
        text = self._rich_text(
            {
                "appid": "100",
                "game_name": "Test Game",
                "status": "Success",
                "total_size": 1000,
                "download_size": 1000,
                "download_duration": 10,
                "ach_status": "Skipped",
                "steamless_status": "Skipped",
            }
        )
        self.assertNotIn("Ach:", text)
        self.assertNotIn("DRM:", text)

    def test_keeps_ach_and_drm_line_when_linux_native_or_non_skipped(self):
        linux_native = self._rich_text(
            {
                "appid": "101",
                "game_name": "Native Game",
                "status": "Success",
                "ach_status": "Skipped",
                "steamless_status": "Skipped (Linux Native)",
            }
        )
        self.assertIn("Ach: Skipped", linux_native)
        self.assertIn("DRM: Skipped (Linux Native)", linux_native)

        drm_clean = self._rich_text(
            {
                "appid": "102",
                "game_name": "Clean Game",
                "status": "Success",
                "ach_status": "Skipped",
                "steamless_status": "Clean",
            }
        )
        self.assertIn("Ach: Skipped • DRM: Clean", drm_clean)

        ach_generated = self._rich_text(
            {
                "appid": "103",
                "game_name": "Ach Game",
                "status": "Success",
                "ach_status": "Generated",
                "steamless_status": "Skipped",
            }
        )
        self.assertIn("Ach: Generated • DRM: Skipped", ach_generated)

    def test_success_and_failure_in_subtitle_and_accessibility_no_indicator(self):
        ok = RecentActivityItemWidget(
            {
                "appid": "100",
                "game_name": "Test Game",
                "success": True,
                "download_size": 1000,
                "total_size": 1000,
                "download_duration": 10,
                "avg_speed": 100.0,
                "ach_status": "Skipped",
                "steamless_status": "Skipped",
            },
            "#8AB4F8",
        )
        # No ✓/✕ indicator or gutter label anywhere in the row.
        self.assertIsNone(ok.indicator_lbl)
        for lbl in ok.findChildren(QLabel):
            self.assertNotIn(getattr(lbl, "full_text", lbl.text()), ("✓", "✕"))
        self.assertTrue(ok.sub_lbl.full_text.startswith("Updated · "))
        self.assertIn("in 10s", ok.sub_lbl.full_text)
        self.assertEqual(ok.lbl.full_text, "Test Game")
        self.assertTrue(ok.accessibleName().startswith("Test Game:"))
        self.assertIn("Updated", ok.accessibleName())
        self.assertNotIn("✓", ok.accessibleName())
        ok.close()

        bad = RecentActivityItemWidget(
            {"appid": "100", "game_name": "Broken Game", "success": False},
            "#8AB4F8",
        )
        self.assertIsNone(bad.indicator_lbl)
        for lbl in bad.findChildren(QLabel):
            self.assertNotIn(getattr(lbl, "full_text", lbl.text()), ("✓", "✕"))
        self.assertEqual(bad.sub_lbl.full_text, "Installation failed")
        self.assertIn("Installation failed", bad.accessibleName())
        self.assertIn("Installation failed", bad.accessibleDescription())
        self.assertNotIn("✕", bad.accessibleName())
        bad.close()

    def test_patch_label_is_called_out_for_patch_updates(self):
        patch_text = self._rich_text(
            {
                "appid": "104",
                "game_name": "Patched Game",
                "status": "Success",
                "total_size": 10_000_000,
                "uncompressed_download_size": 2_000_000,
                "download_size": 1_500_000,
                "download_duration": 5,
                "ach_status": "Skipped",
                "steamless_status": "Skipped",
            }
        )
        self.assertIn("patch", patch_text)
        self.assertIn("Updated ·", patch_text)
        self.assertNotIn("Ach:", patch_text)

        full_text = self._rich_text(
            {
                "appid": "105",
                "game_name": "Full Game",
                "status": "Success",
                "total_size": 10_000_000,
                "uncompressed_download_size": 10_000_000,
                "download_size": 9_500_000,
                "download_duration": 5,
                "ach_status": "Skipped",
                "steamless_status": "Skipped",
            }
        )
        self.assertNotIn("patch", full_text)


if __name__ == "__main__":
    unittest.main()
