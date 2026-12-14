#!/usr/bin/env python3
"""Offline tests for cached artwork in ``DownloadsPreview``.

The ``ImageFetcher`` class is replaced with a fake whose cache directory is
a temp folder of generated images (and whose constructor/URL helpers raise
if ever used), and the worker pool is replaced with a capturing fake so
decode completions can be delivered in a chosen order.  No live network
calls, Steam calls or real cache files are involved.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_downloads_artwork.py
"""

import inspect
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", "/tmp")

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (REPO_ROOT / "src", REPO_ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from PyQt6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PyQt6.QtGui import QColor, QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

import ui.widgets.downloads_preview as preview_module  # noqa: E402
from core.download_status import RUNNING, DownloadStatusState  # noqa: E402
from ui.widgets.downloads_preview import DownloadsPreview  # noqa: E402


class _FakeFetcher:
    """Cache-only stand-in: temp-dir paths, optional RAM bytes, no network."""

    cache_dir = None
    session_data = {}
    path_calls = []
    session_calls = []
    forbidden_calls = []

    def __init__(self, *args, **kwargs):
        raise AssertionError("preview artwork must never instantiate ImageFetcher")

    @classmethod
    def reset(cls, cache_dir):
        cls.cache_dir = Path(cache_dir)
        cls.session_data = {}
        cls.path_calls = []
        cls.session_calls = []
        cls.forbidden_calls = []

    @classmethod
    def get_cache_path(cls, appid):
        cls.path_calls.append(str(appid))
        return cls.cache_dir / f"{appid}.jpg"

    @classmethod
    def get_from_session_cache(cls, appid):
        cls.session_calls.append(str(appid))
        return cls.session_data.get(str(appid))

    @classmethod
    def get_header_image_url(cls, appid):
        cls.forbidden_calls.append(("get_header_image_url", str(appid)))
        raise AssertionError("preview artwork must never build a network URL")

    @classmethod
    def save_to_cache(cls, appid, data):
        cls.forbidden_calls.append(("save_to_cache", str(appid)))
        raise AssertionError("preview artwork must never write the cache")

    @classmethod
    def promote_to_permanent_cache(cls, appid):
        cls.forbidden_calls.append(("promote_to_permanent_cache", str(appid)))
        raise AssertionError("preview artwork must never promote cache entries")


class _CapturedPool:
    """Fake decode pool: records runnables instead of running them."""

    def __init__(self):
        self.jobs = []

    def start(self, runnable):
        self.jobs.append(runnable)


def _app():
    return QApplication.instance() or QApplication([])


class DownloadsPreviewArtworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        # PyQt's default excepthook aborts the whole process on an unhandled
        # slot exception; restore the stdlib hook so a regression surfaces
        # as a readable traceback/test failure instead of an abort.
        cls._prev_excepthook = sys.excepthook
        sys.excepthook = sys.__excepthook__

    @classmethod
    def tearDownClass(cls):
        sys.excepthook = cls._prev_excepthook

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)
        _FakeFetcher.reset(self.cache_dir)
        self._saved_fetcher = preview_module.ImageFetcher
        preview_module.ImageFetcher = _FakeFetcher
        self.addCleanup(self._restore_fetcher)
        self._previews = []

    def _restore_fetcher(self):
        preview_module.ImageFetcher = self._saved_fetcher

    def tearDown(self):
        for preview in list(self._previews):
            self._destroy(preview)
        self._previews = []
        self.app.processEvents()

    # -- helpers -------------------------------------------------------------

    def _destroy(self, preview):
        preview.close()
        preview.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()
        if preview in self._previews:
            self._previews.remove(preview)

    def make_preview(self, *, width=680, show=True):
        preview = DownloadsPreview()
        preview._artwork_pool = _CapturedPool()
        self._previews.append(preview)
        preview.resize(width, 520)
        if show:
            preview.show()
            self.app.processEvents()
        return preview

    def write_image(self, appid, color, fmt="JPEG"):
        path = self.cache_dir / f"{int(appid)}.jpg"
        image = QImage(120, 60, QImage.Format.Format_RGB32)
        image.fill(QColor(color))
        self.assertTrue(image.save(str(path), fmt), f"could not write fake cache image {path}")
        return path

    def jobs_for(self, preview, appid):
        return [job for job in preview._artwork_pool.jobs if job._appid == str(appid)]

    def run_job(self, job):
        job.run()
        self.app.processEvents()

    def run_all_jobs(self, preview, *, reverse=False):
        jobs = list(preview._artwork_pool.jobs)
        if reverse:
            jobs.reverse()
        for job in jobs:
            self.run_job(job)

    def assert_dominant(self, thumbnail, dominant):
        self.assertTrue(thumbnail.has_artwork(), "expected real artwork on thumbnail")
        image = thumbnail.artwork_image()
        self.assertIsNotNone(image)
        color = image.pixelColor(image.width() // 2, image.height() // 2)
        channels = {"red": color.red(), "green": color.green(), "blue": color.blue()}
        self.assertGreater(channels[dominant], 150, f"{dominant} channel too low: {channels}")
        for name, value in channels.items():
            if name != dominant:
                self.assertLess(value, 110, f"non-dominant {name} too high: {channels}")

    def assert_no_forbidden_calls(self):
        self.assertEqual(_FakeFetcher.forbidden_calls, [])

    # -- active card -----------------------------------------------------------

    def test_active_cache_hit_paints_and_same_appid_repeats_without_io(self):
        self.write_image(111, "#ff0000")
        preview = self.make_preview()
        preview.set_active("Alpha", "Update", "1 GB of 2 GB", appid=111)
        self.assertEqual(len(preview._artwork_pool.jobs), 1)
        self.assertFalse(preview.active_thumbnail.has_artwork())

        self.run_job(preview._artwork_pool.jobs[0])
        self.assert_dominant(preview.active_thumbnail, "red")

        # Painted pixmap path (GUI thread) shows the same dominant colour.
        grabbed = preview.active_thumbnail.grab().toImage()
        center = grabbed.pixelColor(grabbed.width() // 2, grabbed.height() // 2)
        self.assertGreater(center.red(), 150)
        self.assertLess(center.green(), 110)

        path_calls = list(_FakeFetcher.path_calls)
        session_calls = list(_FakeFetcher.session_calls)
        preview.set_active("Alpha", "Update", "1.1 GB of 2 GB", appid=111)
        preview.set_active("Alpha", "Update", "1.2 GB of 2 GB", appid="111")
        self.assertEqual(len(preview._artwork_pool.jobs), 1)
        self.assertEqual(_FakeFetcher.path_calls, path_calls)
        self.assertEqual(_FakeFetcher.session_calls, session_calls)
        self.assert_dominant(preview.active_thumbnail, "red")
        self.assert_no_forbidden_calls()

    def test_active_string_appid_is_canonicalised(self):
        self.write_image(444, "#0000ff")
        preview = self.make_preview()
        preview.set_active("Delta", appid="0444")
        self.assertEqual(_FakeFetcher.path_calls, ["444"])
        self.run_job(preview._artwork_pool.jobs[0])
        self.assert_dominant(preview.active_thumbnail, "blue")

    def test_active_miss_corrupt_and_invalid_appids_keep_gradient(self):
        preview = self.make_preview()
        (self.cache_dir / "888.jpg").write_bytes(b"this is not an image")

        preview.set_active("Missing", appid=999)
        preview.set_active("Corrupt", appid=888)
        self.assertEqual(len(preview._artwork_pool.jobs), 2)
        self.run_all_jobs(preview)
        self.assertFalse(preview.active_thumbnail.has_artwork())
        self.assertIsNotNone(preview.active_thumbnail.grab())

        for bad in (0, -1, True, 12.5, "abc", "12.5", "../111", "", "  "):
            preview.set_active("Invalid", appid=bad)
        self.assertEqual(len(preview._artwork_pool.jobs), 2, "invalid AppIDs must not decode")
        self.assertFalse(preview.active_thumbnail.has_artwork())
        self.assert_no_forbidden_calls()

    def test_stale_active_completion_never_overwrites_switched_game(self):
        self.write_image(111, "#ff0000")
        self.write_image(222, "#00ff00")
        preview = self.make_preview()

        preview.set_active("Alpha", appid=111)
        preview.set_active("Beta", appid=222)
        alpha_job, beta_job = preview._artwork_pool.jobs

        self.run_job(alpha_job)  # stale: Alpha is no longer active
        self.assertFalse(preview.active_thumbnail.has_artwork())
        self.run_job(beta_job)
        self.assert_dominant(preview.active_thumbnail, "green")

        # Reverse order on a fresh widget: live game first, stale last.
        other = self.make_preview()
        other.set_active("Alpha", appid=111)
        other.set_active("Beta", appid=222)
        alpha_job, beta_job = other._artwork_pool.jobs
        self.run_job(beta_job)
        self.run_job(alpha_job)
        self.assert_dominant(other.active_thumbnail, "green")
        self.assert_no_forbidden_calls()

    def test_switching_to_no_appid_clears_previous_artwork(self):
        self.write_image(111, "#ff0000")
        preview = self.make_preview()
        preview.set_active("Alpha", appid=111)
        self.run_job(preview._artwork_pool.jobs[0])
        self.assert_dominant(preview.active_thumbnail, "red")

        preview.set_active("Beta")
        self.assertFalse(preview.active_thumbnail.has_artwork())
        self.assertEqual(len(preview._artwork_pool.jobs), 1)

    def test_session_memory_bytes_are_cache_only_hit(self):
        image = QImage(80, 40, QImage.Format.Format_RGB32)
        image.fill(QColor("#0000ff"))
        session_path = self.cache_dir / "session-source.png"
        self.assertTrue(image.save(str(session_path), "PNG"))
        _FakeFetcher.session_data["555"] = session_path.read_bytes()

        preview = self.make_preview()
        preview.set_active("Memory Game", appid=555)
        self.run_job(preview._artwork_pool.jobs[0])
        self.assert_dominant(preview.active_thumbnail, "blue")
        self.assertEqual(_FakeFetcher.session_calls, ["555"])
        self.assertEqual(_FakeFetcher.path_calls, [], "RAM hit must not need the disk path")
        self.assert_no_forbidden_calls()

    # -- queue -----------------------------------------------------------------

    def test_queue_triples_pairs_miss_and_reverse_completion_order(self):
        self.write_image(111, "#ff0000")
        self.write_image(222, "#00ff00")
        preview = self.make_preview()
        preview.set_queue(
            [
                ("Alpha", "Install", 111),
                ("Beta", "Update", 222),
                ("Gamma", "Update"),          # legacy pair: no AppID
                ("Delta", "Install", 999),    # miss: no file
                ("Epsilon", "Install", None),
            ]
        )
        self.assertEqual(len(preview.queue_row_widgets), 5)
        self.assertEqual(len(preview._artwork_pool.jobs), 3)
        thumbs = preview._queue_thumbnails
        self.assertEqual(len(thumbs), 5)

        self.run_all_jobs(preview, reverse=True)
        self.assert_dominant(thumbs[0], "red")
        self.assert_dominant(thumbs[1], "green")
        self.assertFalse(thumbs[2].has_artwork())
        self.assertFalse(thumbs[3].has_artwork())
        self.assertFalse(thumbs[4].has_artwork())
        self.assert_no_forbidden_calls()

    def test_queue_reorder_stale_completion_lands_on_same_game_only(self):
        self.write_image(111, "#ff0000")
        self.write_image(222, "#00ff00")
        preview = self.make_preview()

        preview.set_queue([("Alpha", "Install", 111), ("Beta", "Update", 222)])
        alpha_job, beta_job = preview._artwork_pool.jobs
        # Reorder before either decode completes: no duplicate decodes.
        preview.set_queue([("Beta", "Update", 222), ("Alpha", "Install", 111)])
        self.assertEqual(len(preview._artwork_pool.jobs), 2)
        self.app.processEvents()

        self.run_job(alpha_job)  # was row 0, is now row 1
        thumbs = preview._queue_thumbnails
        self.assertFalse(thumbs[0].has_artwork(), "stale Alpha art hit Beta's new row")
        self.assert_dominant(thumbs[1], "red")

        self.run_job(beta_job)
        self.assert_dominant(thumbs[0], "green")
        self.assert_dominant(thumbs[1], "red")
        self.assert_no_forbidden_calls()

    def test_active_and_queue_share_one_decode_for_same_appid(self):
        self.write_image(111, "#ff0000")
        preview = self.make_preview()
        preview.set_active("Alpha", appid=111)
        preview.set_queue([("Alpha", "Install", 111), ("Alpha again", "Update", 111)])
        self.assertEqual(len(preview._artwork_pool.jobs), 1)

        self.run_job(preview._artwork_pool.jobs[0])
        self.assert_dominant(preview.active_thumbnail, "red")
        for thumb in preview._queue_thumbnails:
            self.assert_dominant(thumb, "red")

    def test_real_async_pool_delivers_artwork_without_abort(self):
        # Unlike the fake-pool tests above (decodes run inline), this uses
        # the real shared QThreadPool: decoding happens on a worker thread
        # and the completion reaches the GUI via a queued signal.  It must
        # arrive, paint, and let the process finish normally (no abort).
        self.write_image(111, "#ff0000")
        self.write_image(222, "#00ff00")
        preview = self.make_preview()
        preview._artwork_pool = preview_module._shared_artwork_pool()
        preview.set_active("Alpha", appid=111)
        preview.set_queue([("Beta", "Update", 222)])

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            self.app.processEvents()
            if preview.active_thumbnail.has_artwork() and preview._queue_thumbnails[0].has_artwork():
                break
            time.sleep(0.005)
        self.app.processEvents()

        self.assert_dominant(preview.active_thumbnail, "red")
        self.assert_dominant(preview._queue_thumbnails[0], "green")
        # Force a full paint through the real async-delivered pixmap path.
        self.assertIsNotNone(preview.active_thumbnail.grab())
        self.assert_no_forbidden_calls()

    def test_large_queue_dedupes_and_stays_usable_narrow(self):
        for index in range(10):
            self.write_image(2000 + index, "#ff0000" if index % 2 else "#00ff00")
        preview = self.make_preview(width=320)
        rows = [(f"Game {i}", "Install", 2000 + (i % 10)) for i in range(120)]
        preview.set_queue(rows)

        self.assertEqual(len(preview.queue_row_widgets), 120)
        self.assertEqual(len(preview._artwork_pool.jobs), 10)
        pool = preview_module._shared_artwork_pool()
        self.assertLessEqual(pool.maxThreadCount(), 2)

        self.run_all_jobs(preview)
        self.assertTrue(preview._queue_thumbnails[0].has_artwork())
        self.assertTrue(preview._queue_thumbnails[1].has_artwork())

        preview.set_active("Game 0")  # show the active card + its buttons
        preview.resize(320, 600)
        self.app.processEvents()
        self.assertGreaterEqual(preview.active_thumbnail.width(), 48)
        for button in (preview.pause_button, preview.cancel_button):
            self.assertGreater(button.width(), 0)
            self.assertGreater(button.height(), 0)
        self.assert_no_forbidden_calls()

    # -- progress / standalone compatibility ------------------------------------

    def test_render_and_progress_ticks_do_no_artwork_io(self):
        self.write_image(111, "#ff0000")
        preview = self.make_preview()
        preview.set_active("Alpha", "Update · 4 min left", "5.04 GB of 8 GB", appid=111)
        preview.set_queue([("Beta", "Install", 111)])
        self.run_all_jobs(preview)
        self.assert_dominant(preview.active_thumbnail, "red")

        path_calls = list(_FakeFetcher.path_calls)
        session_calls = list(_FakeFetcher.session_calls)
        job_count = len(preview._artwork_pool.jobs)
        for percent in range(10):
            preview.render(
                DownloadStatusState(
                    phase=RUNNING,
                    progress=percent,
                    speed_text="12.4 MB/s",
                    controls_visible=True,
                )
            )
            preview.set_active(
                "Alpha", "Update · 4 min left", f"{percent}.00 GB of 8 GB", appid=111
            )
            self.app.processEvents()

        self.assertEqual(_FakeFetcher.path_calls, path_calls)
        self.assertEqual(_FakeFetcher.session_calls, session_calls)
        self.assertEqual(len(preview._artwork_pool.jobs), job_count)
        self.assert_dominant(preview.active_thumbnail, "red")
        self.assert_no_forbidden_calls()

    def test_standalone_pair_api_unchanged(self):
        signature = inspect.signature(DownloadsPreview.set_active)
        appid_param = signature.parameters["appid"]
        self.assertEqual(appid_param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIsNone(appid_param.default)

        preview = self.make_preview()
        # Exact standalone pattern: pairs + positional three-arg set_active.
        preview.set_queue([("Solar Drift", "Install"), ("Echo Valley", "Update")])
        preview.set_active("Northbound", "Update · 4 min left", "5.04 GB of 8 GB")
        preview.render(
            DownloadStatusState(phase=RUNNING, progress=63, speed_text="12.4 MB/s")
        )
        self.assertEqual(len(preview.queue_row_widgets), 2)
        self.assertEqual(preview.queue_count_label.text(), "(2)")
        self.assertEqual(len(preview._artwork_pool.jobs), 0)
        self.assertEqual(_FakeFetcher.path_calls, [])
        self.assertFalse(preview.active_thumbnail.has_artwork())
        self.assertEqual(preview.title_label.text(), "Northbound")
        self.assert_no_forbidden_calls()

    # -- destroyed owner ---------------------------------------------------------

    def test_destroyed_owner_completion_is_harmless_and_isolated(self):
        from PyQt6 import sip

        self.write_image(111, "#ff0000")
        self.write_image(222, "#00ff00")
        preview = self.make_preview()
        preview.set_active("Alpha", appid=111)
        stale_job = preview._artwork_pool.jobs[0]

        survivor = self.make_preview()
        survivor.set_active("Beta", appid=222)
        survivor_job = survivor._artwork_pool.jobs[0]

        self._destroy(preview)
        self.assertTrue(sip.isdeleted(preview))

        self.run_job(stale_job)  # must not crash or touch the survivor
        self.assertFalse(survivor.active_thumbnail.has_artwork())

        self.run_job(survivor_job)
        self.assert_dominant(survivor.active_thumbnail, "green")
        self.assert_no_forbidden_calls()


class UpdateItemRightArtworkPaintTests(unittest.TestCase):
    """Pending-update rows: restored right-edge artwork behind the text."""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._widgets = []

    def tearDown(self):
        for widget in list(self._widgets):
            widget.close()
            widget.deleteLater()
        self._widgets = []
        self.app.processEvents()

    def _sample_art(self, appid):
        from PyQt6.QtGui import QPainter

        path = Path(self._tmp.name) / f"{appid}.jpg"
        image = QImage(460, 215, QImage.Format.Format_RGB32)
        painter = QPainter(image)
        painter.fillRect(0, 0, 230, 215, QColor(230, 60, 140))
        painter.fillRect(230, 0, 230, 215, QColor(250, 210, 40))
        painter.end()
        self.assertTrue(image.save(str(path), "JPG"))
        return path

    def _make_widget(self, appid, *, with_art=True, **kwargs):
        from unittest import mock

        from ui.widgets.updates_panel import UpdateItemWidget

        if with_art:
            art_path = self._sample_art(appid)
        else:
            art_path = Path(self._tmp.name) / "missing.jpg"
        with mock.patch(
            "utils.image_fetcher.ImageFetcher.get_cache_path", return_value=art_path
        ), mock.patch.object(
            __import__("utils.image_fetcher", fromlist=["ImageFetcher"]).ImageFetcher,
            "start",
            lambda self: None,
        ):
            widget = UpdateItemWidget(
                str(appid),
                "Paint Game",
                "#8AB4F8",
                background_color="#111318",
                **kwargs,
            )
        self._widgets.append(widget)
        widget.resize(400, 52)
        widget.show()
        self.app.processEvents()
        return widget

    def test_paint_source_right_aligned_cover_with_vignette(self):
        from ui.widgets.updates_panel import UpdateItemWidget

        source = inspect.getsource(UpdateItemWidget.paintEvent)
        self.assertIn("target_rect = QRect(rect.width() - target_w", source)
        self.assertIn("KeepAspectRatioByExpanding", source)
        self.assertIn("setOpacity(0.20)", source)
        self.assertIn("QLinearGradient", source)

    def test_right_artwork_faint_vignetted_and_tile_cache_separate(self):
        from PyQt6.QtCore import QPoint

        widget = self._make_widget(
            424242,
            badge_text="AT0-M",
            action_text="Sync Keys",
            action_callback=lambda appid: None,
        )
        # Badge/action child widgets paint above the artwork layer.
        self.assertIsNotNone(widget.badge)
        self.assertIsNotNone(widget.action_btn)
        img = widget.grab().toImage()
        right_px = img.pixelColor(QPoint(385, 26))
        left_px = img.pixelColor(QPoint(150, 26))
        # Faint (~0.20) yellow art survives at the right edge...
        self.assertGreater(right_px.red(), left_px.red() + 10)
        self.assertGreater(right_px.red(), right_px.blue() + 10)
        # ...while the vignetted name side of the art rect stays canvas.
        self.assertLess(left_px.red(), 80)
        # Right layer has its own cover cache; the tile crop is untouched.
        self.assertIsNotNone(getattr(widget, "_right_cover_pixmap", None))
        self.assertEqual(widget._right_cover_pixmap.size().width(), 260)
        self.assertEqual(widget._right_cover_pixmap.size().height(), 52)
        # Leading tile suppressed when right-edge artwork paints.
        _tp = img.pixelColor(QPoint(24, 26))
        self.assertEqual((_tp.red(), _tp.green(), _tp.blue()), (30, 32, 37))  # row surface, no tile

    def test_no_artwork_keeps_flat_tile_fallback(self):
        from PyQt6.QtCore import QPoint

        widget = self._make_widget(434343, with_art=False)
        self.assertTrue(widget.pixmap is None or widget.pixmap.isNull())
        img = widget.grab().toImage()
        # Pastel initial tile still paints at the leading slot...
        tile_px = img.pixelColor(QPoint(12, 26))
        self.assertGreater(tile_px.red(), 150)
        # ...and no right-side artwork layer appears (plain row bg only).
        _rp = img.pixelColor(QPoint(385, 26))
        _cp = img.pixelColor(QPoint(200, 26))
        self.assertEqual((_rp.red(), _rp.green(), _rp.blue()), (_cp.red(), _cp.green(), _cp.blue()))


class DownloadsBarThumbnailTests(unittest.TestCase):
    """Footer pill thumbnail: contain-fit whole capsule, alpha-rounded."""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def _pixmap_for(self, image):
        from ui.main_window import MainWindow

        mw = MainWindow.__new__(MainWindow)
        mw.downloads_bar_icon = None  # fall back to the 40px slot
        return mw._downloads_artwork_pixmap(image)

    def _solid(self, width, height, color):
        image = QImage(width, height, QImage.Format.Format_RGB32)
        image.fill(QColor(color))
        return image

    def test_wide_art_contained_not_centre_cropped(self):
        pixmap = self._pixmap_for(self._solid(96, 48, "#c02828"))
        self.assertFalse(pixmap.isNull())
        self.assertEqual(pixmap.width(), 40)
        self.assertEqual(pixmap.height(), 40)
        image = pixmap.toImage()
        # Letterboxed: top/bottom centres are transparent (a centre
        # crop would paint the edges), the middle row is the art.
        self.assertEqual(image.pixelColor(20, 0).alpha(), 0)
        self.assertEqual(image.pixelColor(20, 39).alpha(), 0)
        centre = image.pixelColor(20, 20)
        self.assertGreater(centre.alpha(), 200)
        self.assertGreater(centre.red(), 150)

    def test_tall_art_contained_not_centre_cropped(self):
        pixmap = self._pixmap_for(self._solid(48, 96, "#2848c0"))
        image = pixmap.toImage()
        self.assertEqual(image.pixelColor(0, 20).alpha(), 0)
        self.assertEqual(image.pixelColor(39, 20).alpha(), 0)
        centre = image.pixelColor(20, 20)
        self.assertGreater(centre.alpha(), 200)
        self.assertGreater(centre.blue(), 150)

    def test_corners_alpha_rounded_centre_opaque(self):
        pixmap = self._pixmap_for(self._solid(48, 48, "#28a028"))
        image = pixmap.toImage()
        for x, y in ((0, 0), (39, 0), (0, 39), (39, 39)):
            self.assertEqual(image.pixelColor(x, y).alpha(), 0, (x, y))
        centre = image.pixelColor(20, 20)
        self.assertGreater(centre.alpha(), 200)
        self.assertGreater(centre.green(), 130)
        # Edge midpoints survive the rounding.
        self.assertGreater(image.pixelColor(20, 2).alpha(), 200)
        self.assertGreater(image.pixelColor(2, 20).alpha(), 200)

    def test_empty_image_returns_null_pixmap(self):
        self.assertTrue(self._pixmap_for(QImage()).isNull())


if __name__ == "__main__":
    unittest.main(verbosity=2)
