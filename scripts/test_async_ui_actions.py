#!/usr/bin/env python3
"""Stage 2 async UI actions: delayed fake work must not block the GUI thread.

Covers the three moved-off-thread paths:

* ``MainWindow`` drag-drop packaging (directory walk + temp zip) via
  ``TaskRunner`` -- accepted/cancelled/error/duplicate/deleted-owner cases
  and the temp-zip lifetime;
* WebUI ``systemctl`` service buttons via ``TaskRunner`` -- success,
  duplicate starts, command failure, deleted dialog;
* Companions tab -- the ``qrencode`` subprocess during page build via the
  ``_Job`` helper (retained independently of the dialog; delivery
  suppressed after close/destruction), while rotate-token / revoke-device
  stay synchronous and serialized so concurrent read/modify/write cycles
  cannot lose a revocation.

All external work is faked with delayed stubs whose delay would stall the
heartbeat timer if it ran on the GUI thread. The wait/claim helper pumps
the Qt event loop until a predicate holds, so the assertions are about
*where* work ran and *whether* its result arrived -- not about wall-clock
speedups (no fragile timing thresholds beyond generous heartbeat bounds).

Run hermetically, e.g.::

    PYTHONPATH=src QT_QPA_PLATFORM=offscreen \
    HOME=$PWD/.test_custom_work/test-home \
    XDG_CONFIG_HOME=$PWD/.test_custom_work/test-xdg-config \
    XDG_DATA_HOME=$PWD/.test_custom_work/test-xdg-data \
    XDG_CACHE_HOME=$PWD/.test_custom_work/test-xdg-cache \
    XDG_RUNTIME_DIR=$PWD/.test_custom_work/test-runtime \
    TMPDIR=$PWD/.test_custom_work/test-tmp \
        python3 scripts/test_async_ui_actions.py
"""

from __future__ import annotations

import gc
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6.QtCore import QMimeData, QTimer, QUrl  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
    QDialog,
)

_app = QApplication.instance() or QApplication([])

from ui.main_window import MainWindow  # noqa: E402
from ui.dialogs.settings_tabs import companions_tab, webui_tab  # noqa: E402
from ui.dialogs.themed_message_box import ThemedMessageBox  # noqa: E402
from utils import companions as comp  # noqa: E402

_GUI_TID = threading.get_ident()
DELAY = 0.6


def _make_png_bytes() -> bytes:
    """A real PNG generated on the GUI thread (a bad constant silently hid
    the QR label in an earlier version of this test)."""
    from PyQt6.QtCore import QBuffer, QByteArray, QIODevice
    from PyQt6.QtGui import QColor, QPixmap

    pixmap = QPixmap(4, 4)
    pixmap.fill(QColor("#ffffff"))
    byte_array = QByteArray()
    buffer = QBuffer(byte_array)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    pixmap.save(buffer, "PNG")
    data = bytes(buffer.data())
    buffer.close()
    return data


def pump_until(predicate, timeout: float = 10.0, interval: float = 0.01) -> bool:
    """Heavy wait/claim helper: pump the Qt loop until predicate() or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        _app.processEvents()
        time.sleep(interval)
    _app.processEvents()
    return bool(predicate())


class Heartbeat:
    """Records 20 ms QTimer ticks; a blocked GUI thread shows up as a gap."""

    def __init__(self):
        self.ticks: list[float] = []
        self.timer = QTimer()
        self.timer.setInterval(20)
        self.timer.timeout.connect(lambda: self.ticks.append(time.monotonic()))
        self._started_at = None

    def start(self):
        self.ticks = []
        self._started_at = time.monotonic()
        self.timer.start()
        return self

    def stop(self):
        self.timer.stop()

    def max_gap(self) -> float:
        marks = ([self._started_at] if self._started_at else []) + self.ticks
        gaps = [b - a for a, b in zip(marks, marks[1:])]
        return max(gaps) if gaps else 0.0


class _Base(unittest.TestCase):
    def setUp(self):
        self._heartbeats: list[Heartbeat] = []
        self._widgets: list[QWidget] = []

    def tearDown(self):
        for hb in self._heartbeats:
            hb.stop()
        for widget in self._widgets:
            try:
                widget.close()
                widget.deleteLater()
            except RuntimeError:
                pass
        self._widgets.clear()
        _app.processEvents()
        try:
            from utils.task_runner import TaskRunner

            TaskRunner.stop_all_active()
        except Exception:
            pass
        _app.processEvents()
        gc.collect()
        _app.processEvents()

    def heartbeat(self) -> Heartbeat:
        hb = Heartbeat().start()
        self._heartbeats.append(hb)
        return hb

    def track(self, widget):
        self._widgets.append(widget)
        return widget

    def assert_heartbeat_alive(self, hb: Heartbeat, min_ticks: int = 8):
        # A worker-thread delay produces many ticks and no long gap; the
        # same delay on the GUI thread would produce ~0 ticks and a gap
        # of roughly the full delay.
        self.assertGreaterEqual(len(hb.ticks), min_ticks, "heartbeat barely ticked")
        self.assertLess(hb.max_gap(), DELAY * 0.8, f"heartbeat gap {hb.max_gap():.2f}s")


# --------------------------------------------------------------------------
# Drag-drop packaging


class _FakeJobQueue:
    def __init__(self):
        self.job_queue: list[dict] = []
        self.added: list[tuple] = []

    def add_job(self, path, metadata=None):
        self.added.append((path, metadata, Path(path).exists()))
        self.job_queue.append({"path": path, "metadata": metadata})


class _FakeTaskManager:
    is_processing = False


class _DropOwner(QWidget):
    """Minimal stand-in reusing MainWindow's drop methods verbatim."""

    dropEvent = MainWindow.dropEvent
    _start_drop_packaging = MainWindow._start_drop_packaging
    _on_drop_packaged = MainWindow._on_drop_packaged
    _on_drop_packaging_error = MainWindow._on_drop_packaging_error
    _track_drop_temp = MainWindow._track_drop_temp
    _schedule_drop_temp_sweep = MainWindow._schedule_drop_temp_sweep
    _sweep_drop_temp_files = MainWindow._sweep_drop_temp_files
    _unlink_drop_temp = staticmethod(MainWindow._unlink_drop_temp)
    _package_dropped_files = staticmethod(MainWindow._package_dropped_files)

    def __init__(self):
        super().__init__()
        self.accent_color = "#a1c9fd"
        self.job_queue = _FakeJobQueue()
        self.task_manager = _FakeTaskManager()


class _FakeConfirmDialog:
    result = QDialog.DialogCode.Accepted
    exec_count = 0
    zip_paths: list[str] = []

    def __init__(self, parent=None, zip_path="", accent_color=None, **kwargs):
        self.zip_path = zip_path

    def exec(self):
        type(self).exec_count += 1
        type(self).zip_paths.append(self.zip_path)
        return type(self).result

    def get_metadata(self):
        return {"appid": "480"}


def _drop_event(paths):
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])

    class _Event:
        def mimeData(self):
            return mime

    return _Event()


def _make_drop_tree(root: Path, files: int = 25) -> Path:
    drop_dir = root / "dropped"
    (drop_dir / "sub").mkdir(parents=True)
    for i in range(files):
        (drop_dir / f"game_{i}.lua").write_text(f"-- fixture {i}\naddappid(480)\n")
    (drop_dir / "sub" / "game_999.manifest").write_bytes(b"fake-manifest")
    (drop_dir / "notes.txt").write_text("must be ignored")
    return drop_dir


class DropPackagingTests(_Base):
    def setUp(self):
        super().setUp()
        _FakeConfirmDialog.exec_count = 0
        _FakeConfirmDialog.zip_paths = []
        _FakeConfirmDialog.result = QDialog.DialogCode.Accepted
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _delayed_worker(self, counter):
        real = MainWindow._package_dropped_files

        def _delayed(paths, cancel_event=None):
            counter.append(threading.get_ident())
            time.sleep(DELAY)
            return real(paths, cancel_event)

        return _delayed

    def test_worker_collects_zips_loose_files_and_dedupes(self):
        drop_dir = _make_drop_tree(self.root, files=3)
        user_zip = self.root / "user.zip"
        user_zip.write_bytes(b"user-supplied")
        loose = self.root / "alone.lua"
        loose.write_text("-- loose\n")
        # Same basename as a collected file: must be de-duplicated by arcname.
        dupe = self.root / "game_0.lua"
        dupe.write_text("-- dupe\n")

        import zipfile

        result = MainWindow._package_dropped_files(
            [str(drop_dir), str(user_zip), str(loose), str(dupe)], None
        )
        self.addCleanup(lambda: Path(result["temp_path"]).unlink(missing_ok=True))
        self.assertIsNone(result["error"])
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["zips"][0], str(user_zip))
        self.assertTrue(Path(result["temp_path"]).exists())
        self.assertEqual(result["packaged"], 6)  # 3 lua + 1 manifest + loose + dupe
        with zipfile.ZipFile(result["temp_path"]) as zf:
            names = zf.namelist()
        self.assertEqual(len(names), 5)  # dupe basename written once
        self.assertIn("game_0.lua", names)
        self.assertIn("game_999.manifest", names)
        self.assertNotIn("notes.txt", names)

    def test_worker_error_and_cancellation_leave_no_temp(self):
        result = MainWindow._package_dropped_files(
            [str(self.root / "missing.lua")], None
        )
        self.assertIsNotNone(result["error"])
        self.assertIsNone(result["temp_path"])

        cancel = threading.Event()
        cancel.set()
        drop_dir = _make_drop_tree(self.root / "second", files=2)
        result = MainWindow._package_dropped_files([str(drop_dir)], cancel)
        self.assertTrue(result["cancelled"])
        self.assertIsNone(result["temp_path"])

    def test_drop_async_accept_temp_lifetime_until_job_done(self):
        drop_dir = _make_drop_tree(self.root)
        owner = self.track(_DropOwner())
        worker_tids: list[int] = []
        delayed = self._delayed_worker(worker_tids)
        hb = self.heartbeat()
        with (
            mock.patch.object(_DropOwner, "_package_dropped_files", staticmethod(delayed)),
            mock.patch(
                "ui.dialogs.zip_confirm_dialog.ZipImportConfirmationDialog",
                _FakeConfirmDialog,
            ),
        ):
            owner.dropEvent(_drop_event([drop_dir]))
            # dropEvent returned while the worker is still sleeping: the
            # confirmation dialog cannot have run yet.
            self.assertEqual(_FakeConfirmDialog.exec_count, 0)
            self.assertTrue(pump_until(lambda: _FakeConfirmDialog.exec_count >= 1))
            self.assert_heartbeat_alive(hb)
            self.assertEqual(len(worker_tids), 1)
            self.assertNotEqual(worker_tids[0], _GUI_TID)

            self.assertEqual(len(owner.job_queue.added), 1)
            temp_path, metadata, existed_at_add = owner.job_queue.added[0]
            self.assertTrue(existed_at_add, "temp zip must exist when job is queued")
            self.assertEqual(metadata, {"appid": "480"})

            # While the job is queued/processing the sweep must keep it...
            owner._sweep_drop_temp_files()
            self.assertTrue(Path(temp_path).exists())
            # ...and once the job is gone the sweep removes it.
            owner.job_queue.job_queue.clear()
            owner.task_manager.is_processing = False
            owner._sweep_drop_temp_files()
            self.assertFalse(Path(temp_path).exists())

    def test_drop_cancel_removes_temp_and_queues_nothing(self):
        _FakeConfirmDialog.result = QDialog.DialogCode.Rejected
        drop_dir = _make_drop_tree(self.root)
        owner = self.track(_DropOwner())
        worker_tids: list[int] = []
        with (
            mock.patch.object(
                _DropOwner, "_package_dropped_files",
                staticmethod(self._delayed_worker(worker_tids)),
            ),
            mock.patch(
                "ui.dialogs.zip_confirm_dialog.ZipImportConfirmationDialog",
                _FakeConfirmDialog,
            ),
        ):
            owner.dropEvent(_drop_event([drop_dir]))
            self.assertTrue(pump_until(lambda: _FakeConfirmDialog.exec_count >= 1))
            self.assertTrue(
                pump_until(lambda: not Path(_FakeConfirmDialog.zip_paths[0]).exists())
            )
            self.assertEqual(owner.job_queue.added, [])

    def test_drop_worker_failure_reports_error_without_dialog(self):
        drop_dir = _make_drop_tree(self.root, files=2)
        owner = self.track(_DropOwner())
        captured: list[tuple] = []

        def _boom(paths, cancel_event=None):
            raise RuntimeError("zip boom")

        with (
            mock.patch.object(_DropOwner, "_package_dropped_files", staticmethod(_boom)),
            mock.patch(
                "ui.dialogs.zip_confirm_dialog.ZipImportConfirmationDialog",
                _FakeConfirmDialog,
            ),
            mock.patch.object(
                ThemedMessageBox, "critical",
                staticmethod(lambda *a, **k: captured.append((a, k))),
            ),
        ):
            owner.dropEvent(_drop_event([drop_dir]))
            self.assertTrue(pump_until(lambda: bool(captured)))
            self.assertEqual(_FakeConfirmDialog.exec_count, 0)
            self.assertIn("zip boom", str(captured[0][0]))
            self.assertEqual(owner.job_queue.added, [])

    def test_drop_duplicate_start_ignored(self):
        drop_dir = _make_drop_tree(self.root, files=3)
        owner = self.track(_DropOwner())
        worker_tids: list[int] = []
        with (
            mock.patch.object(
                _DropOwner, "_package_dropped_files",
                staticmethod(self._delayed_worker(worker_tids)),
            ),
            mock.patch(
                "ui.dialogs.zip_confirm_dialog.ZipImportConfirmationDialog",
                _FakeConfirmDialog,
            ),
        ):
            owner.dropEvent(_drop_event([drop_dir]))
            owner.dropEvent(_drop_event([drop_dir]))  # duplicate while running
            self.assertTrue(pump_until(lambda: _FakeConfirmDialog.exec_count >= 1))
            self.assertTrue(pump_until(lambda: len(owner.job_queue.added) >= 1))
            self.assertEqual(len(worker_tids), 1)
            self.assertEqual(len(owner.job_queue.added), 1)

    def test_drop_deleted_owner_shows_no_dialog(self):
        drop_dir = _make_drop_tree(self.root, files=3)
        owner = self.track(_DropOwner())
        worker_tids: list[int] = []
        captured: list[tuple] = []
        with (
            mock.patch.object(
                _DropOwner, "_package_dropped_files",
                staticmethod(self._delayed_worker(worker_tids)),
            ),
            mock.patch(
                "ui.dialogs.zip_confirm_dialog.ZipImportConfirmationDialog",
                _FakeConfirmDialog,
            ),
            mock.patch.object(
                ThemedMessageBox, "critical",
                staticmethod(lambda *a, **k: captured.append((a, k))),
            ),
        ):
            owner.dropEvent(_drop_event([drop_dir]))
            self.assertTrue(pump_until(lambda: len(worker_tids) >= 1))
            # Destroy the owner outright (deleteLater is not guaranteed to
            # be processed by bare processEvents() pumps for hidden widgets).
            from PyQt6 import sip

            sip.delete(owner)
            _app.processEvents()
            self.assertTrue(sip.isdeleted(owner))
            # Give the (retired) worker time to finish and try to deliver;
            # pump_until returns False here by construction (we only wait).
            pump_until(lambda: False, timeout=DELAY + 0.8)
            self.assertEqual(_FakeConfirmDialog.exec_count, 0)
            self.assertEqual(captured, [])


# --------------------------------------------------------------------------
# WebUI systemctl buttons


class _WebuiDialog(QWidget):
    def __init__(self):
        super().__init__()
        self.main_window = None
        self.service_status_label = QLabel("Checking...", self)
        self.service_boot_label = QLabel("Checking...", self)
        self.start_service_btn = QPushButton("Start Service", self)
        self.stop_service_btn = QPushButton("Stop Service", self)
        self.enable_boot_btn = QPushButton("Enable on Boot", self)
        self.disable_boot_btn = QPushButton("Disable on Boot", self)


class WebuiServiceTests(_Base):
    def _fake_dialog(self):
        return self.track(_WebuiDialog())

    def _patches(self, fake_run):
        return (
            mock.patch.object(webui_tab, "get_service_status", lambda: "running"),
            mock.patch.object(webui_tab, "is_service_enabled", lambda: True),
            mock.patch("ui.dialogs.settings_tabs.webui_tab.subprocess.run", fake_run),
        )

    def test_start_service_async_heartbeat_and_status_applied(self):
        dlg = self._fake_dialog()
        calls: list = []
        done = threading.Event()

        def fake_run(cmd, *a, **k):
            calls.append({"cmd": cmd, "tid": threading.get_ident()})
            time.sleep(DELAY)
            done.set()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        hb = self.heartbeat()
        patches = self._patches(fake_run)
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        try:
            webui_tab.start_service(dlg)
            # Returned immediately with buttons disabled; systemctl still running.
            self.assertFalse(done.is_set())
            self.assertFalse(dlg.start_service_btn.isEnabled())
            applied = pump_until(
                lambda: done.is_set() and not dlg.start_service_btn.isEnabled()
            )
            self.assertTrue(applied, "service status was not applied after run")
            self.assert_heartbeat_alive(hb)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["cmd"][:3], ["systemctl", "--user", "start"])
            self.assertNotEqual(calls[0]["tid"], _GUI_TID)
        finally:
            for p in patches:
                p.stop()

    def test_service_duplicate_starts_ignored(self):
        dlg = self._fake_dialog()
        calls: list = []
        done = threading.Event()

        def fake_run(cmd, *a, **k):
            calls.append(cmd)
            time.sleep(DELAY)
            done.set()
            return subprocess.CompletedProcess(cmd, 0, "", "")

        patches = self._patches(fake_run)
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        try:
            webui_tab.start_service(dlg)
            webui_tab.start_service(dlg)
            webui_tab.stop_service(dlg)
            webui_tab.enable_boot(dlg)
            self.assertTrue(pump_until(lambda: done.is_set()))
            self.assertTrue(
                pump_until(lambda: not dlg.start_service_btn.isEnabled())
            )
            self.assertEqual(len(calls), 1)
        finally:
            for p in patches:
                p.stop()

    def test_service_failure_reports_and_reenables(self):
        dlg = self._fake_dialog()
        captured: list[tuple] = []

        def fake_run(cmd, *a, **k):
            time.sleep(0.2)
            return subprocess.CompletedProcess(cmd, 1, "", "boom unit")

        patches = self._patches(fake_run)
        crit = mock.patch.object(
            ThemedMessageBox, "critical",
            staticmethod(lambda *a, **k: captured.append((a, k))),
        )
        for p in (*patches, crit):
            p.start()
        self.addCleanup(lambda: [p.stop() for p in (*patches, crit)])
        try:
            webui_tab.start_service(dlg)
            self.assertTrue(pump_until(lambda: bool(captured)))
            self.assertIn("boom unit", str(captured[0][0]))
            self.assertTrue(dlg.start_service_btn.isEnabled())
            self.assertTrue(dlg.stop_service_btn.isEnabled())
        finally:
            for p in (*patches, crit):
                p.stop()

    def test_service_deleted_dialog_no_dialog_no_crash(self):
        # A *failing* command is used on purpose: if the dialog were still
        # alive the failure would (correctly) raise a critical dialog, so
        # "nothing captured" can only pass when delivery was suppressed.
        dlg = self._fake_dialog()
        captured: list[tuple] = []
        started = threading.Event()
        done = threading.Event()

        def fake_run(cmd, *a, **k):
            started.set()
            time.sleep(DELAY)
            done.set()
            return subprocess.CompletedProcess(cmd, 1, "", "boom unit")

        patches = self._patches(fake_run)
        crit = mock.patch.object(
            ThemedMessageBox, "critical",
            staticmethod(lambda *a, **k: captured.append((a, k))),
        )
        for p in (*patches, crit):
            p.start()
        self.addCleanup(lambda: [p.stop() for p in (*patches, crit)])
        try:
            webui_tab.start_service(dlg)
            self.assertTrue(pump_until(lambda: started.is_set()))
            from PyQt6 import sip

            sip.delete(dlg)
            _app.processEvents()
            self.assertTrue(sip.isdeleted(dlg))
            self.assertTrue(pump_until(lambda: done.is_set(), timeout=10.0))
            pump_until(lambda: False, timeout=0.8)
            self.assertEqual(captured, [])
        finally:
            for p in (*patches, crit):
                p.stop()


# --------------------------------------------------------------------------
# Companions tab


class _CompanionDialog(QWidget):
    accent_color = "#a1c9fd"

    class _Settings:
        @staticmethod
        def value(key, default=None, type=None):  # noqa: A002 - Qt signature
            return default

    settings = _Settings()

    def _create_card_frame(self, title=""):
        card = QFrame(self)
        layout = QVBoxLayout(card)
        if title:
            layout.addWidget(QLabel(title, card))
        return card, layout


class CompanionsTabTests(_Base):
    def _dialog_patches(self, paired):
        return (
            mock.patch.object(comp, "epsilon_console_get", lambda *a, **k: {}),
            mock.patch.object(comp, "is_epsilon_lan_enabled", lambda: False),
            mock.patch.object(comp, "epsilon_lan_url", lambda: "http://127.0.0.1:1952/"),
            mock.patch.object(comp, "list_paired_devices", lambda: paired),
            mock.patch.object(comp, "epsilon_console_token", lambda: "tok"),
        )

    def _build_card(self, paired=None, active_url=""):
        dlg = self.track(_CompanionDialog())
        dlg._active_pair_url = active_url
        page = QWidget(dlg)
        page_lay = QVBoxLayout(page)
        rebuild_calls: list[int] = []
        companions_tab._epsilon_console_card(
            dlg, page_lay, {"console_token": "tok"},
            lambda: rebuild_calls.append(1),
        )
        return dlg, rebuild_calls

    @staticmethod
    def _find_button(dlg, text):
        for btn in dlg.findChildren(QPushButton):
            if btn.text() == text:
                return btn
        return None

    def test_qr_subprocess_runs_off_gui_thread(self):
        calls: list = []
        done = threading.Event()
        png = _make_png_bytes()

        def fake_run(cmd, *a, **k):
            calls.append({"cmd": cmd, "tid": threading.get_ident()})
            time.sleep(DELAY)
            done.set()
            return subprocess.CompletedProcess(cmd, 0, png, b"")

        patches = (
            *self._dialog_patches([]),
            mock.patch("shutil.which", return_value="/fake/qrencode"),
            mock.patch("subprocess.run", fake_run),
        )
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        hb = self.heartbeat()
        try:
            dlg, _rebuilds = self._build_card(active_url="http://127.0.0.1:1952/#pair=abc")
            self.assertFalse(done.is_set(), "page build blocked on qrencode")
            has_pixmap = lambda: any(  # noqa: E731
                not lbl.pixmap().isNull()
                for lbl in dlg.findChildren(QLabel)
                if lbl.pixmap() is not None
            )
            self.assertTrue(pump_until(has_pixmap), "QR pixmap never applied")
            self.assert_heartbeat_alive(hb)
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(calls[0]["tid"], _GUI_TID)
        finally:
            for p in patches:
                p.stop()

    def test_rotate_token_synchronous_and_serialized(self):
        # Rotate is a tiny settings-file rewrite. It deliberately stayed
        # synchronous (serialized with revoke on the GUI thread): concurrent
        # async read/modify/write cycles on the shared settings file can
        # lose updates. The real rotate runs; only the file write is faked.
        written: dict = {}

        def fake_update(mapping, **kwargs):
            written.update(mapping)
            written["_tid"] = threading.get_ident()
            return True

        patches = (
            *self._dialog_patches([]),
            mock.patch.object(comp, "update_companion_settings", fake_update),
            mock.patch.object(
                ThemedMessageBox, "question",
                staticmethod(lambda *a, **k: ThemedMessageBox.StandardButton.Yes),
            ),
        )
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        try:
            dlg, rebuilds = self._build_card()
            btn = self._find_button(dlg, "New token")
            self.assertIsNotNone(btn)
            btn.click()
            # Synchronous: mutation and rebuild are done when click returns.
            self.assertEqual(rebuilds, [1])
            self.assertEqual(written["_tid"], _GUI_TID)
            token = written[comp.CONSOLE_TOKEN_KEY]
            self.assertTrue(str(token).startswith("at0m_"))
        finally:
            for p in patches:
                p.stop()

    def test_two_revocations_cannot_lose_updates(self):
        # The real revoke read/filter/write runs against a dict-backed
        # stand-in for the shared settings file. Both revocations go
        # through the button on the same page instance; because each is
        # synchronous and serialized, the second read sees the first
        # revocation's write and neither update is lost.
        store = {
            "devices": [
                {"id": "dev1", "name": "Phone One", "created_at": 1700000000},
                {"id": "dev2", "name": "Phone Two", "created_at": 1700000001},
                {"id": "dev3", "name": "Phone Three", "created_at": 1700000002},
            ]
        }

        def list_devices():
            return [dict(d) for d in store["devices"]]

        def fake_update(mapping, **kwargs):
            store["devices"] = [dict(d) for d in mapping["paired_devices"]]
            return True

        patches = (
            mock.patch.object(comp, "epsilon_console_get", lambda *a, **k: {}),
            mock.patch.object(comp, "is_epsilon_lan_enabled", lambda: False),
            mock.patch.object(comp, "epsilon_lan_url", lambda: "http://127.0.0.1:1952/"),
            mock.patch.object(comp, "epsilon_console_token", lambda: "tok"),
            mock.patch.object(comp, "list_paired_devices", list_devices),
            mock.patch.object(comp, "update_companion_settings", fake_update),
            mock.patch.object(
                ThemedMessageBox, "question",
                staticmethod(lambda *a, **k: ThemedMessageBox.StandardButton.Yes),
            ),
        )
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        try:
            dlg, rebuilds = self._build_card()
            revoke_btns = [
                b for b in dlg.findChildren(QPushButton) if b.text() == "🗑"
            ]
            self.assertEqual(len(revoke_btns), 3)
            # Note: the rebuild stub only counts calls, so the same page's
            # buttons stay clickable -- exactly the serialized sequence a
            # rebuilt page would perform one click at a time.
            revoke_btns[0].click()
            self.assertEqual(
                [d["id"] for d in store["devices"]], ["dev2", "dev3"]
            )
            revoke_btns[1].click()
            self.assertEqual([d["id"] for d in store["devices"]], ["dev3"])
            self.assertEqual(rebuilds, [1, 1])
        finally:
            for p in patches:
                p.stop()

    def test_job_owner_destruction_mid_job_no_abort_no_late_delivery(self):
        # Real C++ destruction of the owner while its _Job is sleeping: the
        # unparented QThread must survive (no fatal abort), finish on its
        # own, be released from retention, and never deliver its callback.
        from PyQt6 import sip

        owner = self.track(QWidget())
        started = threading.Event()
        fn_done = threading.Event()
        delivered: list = []

        def slow():
            started.set()
            time.sleep(DELAY)
            fn_done.set()
            return "result"

        companions_tab._start(owner, slow, delivered.append)
        self.assertTrue(pump_until(lambda: started.is_set()))
        sip.delete(owner)
        _app.processEvents()
        self.assertTrue(sip.isdeleted(owner))
        self.assertTrue(pump_until(lambda: fn_done.is_set(), timeout=10.0))
        pump_until(lambda: False, timeout=0.8)  # grace for any late delivery
        self.assertEqual(delivered, [])
        self.assertTrue(
            pump_until(lambda: not companions_tab._LIVE_COMPANION_JOBS, timeout=5.0),
            "finished job was not released from retention",
        )

    def test_job_close_suppresses_late_delivery(self):
        # Closing (accept -> finished) without destroying the dialog must
        # also suppress delivery of a job that finishes afterwards.
        from PyQt6 import sip

        dlg = self.track(QDialog())
        started = threading.Event()
        fn_done = threading.Event()
        delivered: list = []

        def slow():
            started.set()
            time.sleep(DELAY)
            fn_done.set()
            return "result"

        companions_tab._start(dlg, slow, delivered.append)
        self.assertTrue(pump_until(lambda: started.is_set()))
        dlg.accept()
        self.assertFalse(sip.isdeleted(dlg))
        self.assertTrue(pump_until(lambda: fn_done.is_set(), timeout=10.0))
        pump_until(lambda: False, timeout=0.8)
        self.assertEqual(delivered, [])
        self.assertTrue(
            pump_until(lambda: not companions_tab._LIVE_COMPANION_JOBS, timeout=5.0)
        )

    def test_qr_owner_destruction_mid_job_no_abort(self):
        # The QR job specifically: destroy the dialog while qrencode (faked
        # slow) is still running. No abort, retention drains afterwards.
        from PyQt6 import sip

        calls: list = []
        started = threading.Event()
        done = threading.Event()
        png = _make_png_bytes()

        def fake_run(cmd, *a, **k):
            calls.append(cmd)
            started.set()
            time.sleep(DELAY)
            done.set()
            return subprocess.CompletedProcess(cmd, 0, png, b"")

        patches = (
            *self._dialog_patches([]),
            mock.patch("shutil.which", return_value="/fake/qrencode"),
            mock.patch("subprocess.run", fake_run),
        )
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in patches])
        try:
            dlg, _rebuilds = self._build_card(
                active_url="http://127.0.0.1:1952/#pair=abc"
            )
            self.assertTrue(pump_until(lambda: started.is_set()))
            sip.delete(dlg)
            _app.processEvents()
            self.assertTrue(sip.isdeleted(dlg))
            self.assertTrue(pump_until(lambda: done.is_set(), timeout=10.0))
            self.assertEqual(len(calls), 1)
            self.assertTrue(
                pump_until(
                    lambda: not companions_tab._LIVE_COMPANION_JOBS, timeout=10.0
                ),
                "QR job retention did not drain after owner destruction",
            )
        finally:
            for p in patches:
                p.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
