#!/usr/bin/env python3
"""Hermetic end-to-end recovery regression at real production seams.

Chain under test (no mocks of the units under test):
  real DownloadDepotsTask._prepare_downloads (local depotcache manifests)
  -> real OmegaDownloadTask + REAL bundled omega_factor worker over a
     loopback HTTP CDN (synthetic encrypted chunks/manifests, two depots)
  -> worker failure on depot 482 (404s) -> task error
  -> real prep cleanup deletes temp manifests
  -> restart discovery (core.omega_resume.inspect_omega_job)
  -> durable-cache restoration + bound Rust `resume -remaining-only`
  -> pending-finalization marker -> finalization-only discovery
  -> real PostInstallMixin finalization against a REAL SQLite DB made
     read-only (must fail the job, publish nothing, retain recovery)
  -> DB writable again -> finalization succeeds, durable ack written by
     the real worker, rediscovery suppressed.

Private HOME/XDG throughout: no developer config, Steam, or network.
"""

import atexit
import hashlib
import json
import os
import struct
import tempfile
import threading
import time
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

# Private HOME/cache must be in place before any src module reads paths.
# The root is owned by a TemporaryDirectory that is cleaned up at
# process exit (after the DB singleton is closed); per-test case dirs
# under it are registered with addCleanup in setUp so they are removed
# even when setUp itself fails part-way (tearDown would not run).
_E2E_TMP = tempfile.TemporaryDirectory(prefix="omega-recovery-e2e-")
_E2E_ROOT = Path(_E2E_TMP.name)


def _close_db_singleton():
    """Close the DatabaseManager singleton (if imported) before the
    owned fixture root is destroyed; safe to call at exit."""
    import sys as _sys

    mod = _sys.modules.get("managers.db_manager")
    cls = getattr(mod, "DatabaseManager", None) if mod is not None else None
    inst = getattr(cls, "_instance", None) if cls is not None else None
    if inst is None:
        return
    conn = getattr(inst, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    try:
        cls._instance = None
    except Exception:
        pass


def _make_tree_writable(root):
    """Chmod the owned fixture tree writable so cleanup can unlink
    read-only DB/config files and dirs left by a failing test.
    Symlinks are never followed or chmodded."""
    root = Path(root)
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                os.chmod(path, 0o700 if path.is_dir() else 0o600)
            except OSError:
                pass
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


def _cleanup_e2e_root():
    _close_db_singleton()
    _make_tree_writable(_E2E_ROOT)
    try:
        _E2E_TMP.cleanup()
    except Exception:
        pass


atexit.register(_cleanup_e2e_root)

_HOME = Path(_E2E_ROOT) / "home"
(_HOME / ".local" / "share").mkdir(parents=True)
(_HOME / ".config").mkdir(parents=True)
_RUNTIME = Path(_E2E_ROOT) / "runtime"
_RUNTIME.mkdir(parents=True)
os.environ["HOME"] = str(_HOME)
os.environ["XDG_DATA_HOME"] = str(_HOME / ".local" / "share")
os.environ["XDG_CONFIG_HOME"] = str(_HOME / ".config")
os.environ["XDG_RUNTIME_DIR"] = str(_RUNTIME)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

# zstandard (pinned in requirements.txt) replaces the Python 3.14-only
# stdlib compression.zstd; it emits standard zstd frames the worker
# decompresses identically, and exists on the Python 3.13 CI runner.
import zstandard as _zstandard  # noqa: E402
from PyQt6.QtCore import QObject  # noqa: E402
from managers.emulation.chmod import ChmodMixin  # noqa: E402
from managers.emulation.goldberg import GoldbergMixin  # noqa: E402
from managers.emulation.steamless import SteamlessMixin  # noqa: E402
from managers.finalize.post_install import PostInstallMixin  # noqa: E402
from cryptography.hazmat.primitives import padding as _sym_padding  # noqa: E402
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402

KEYS = {"481": bytes([0x42] * 32), "482": bytes([0x43] * 32)}


def _varint(out: bytearray, v: int) -> None:
    while True:
        if v < 0x80:
            out.append(v)
            break
        out.append((v & 0x7F) | 0x80)
        v >>= 7


def _tag(out: bytearray, field: int, wire: int) -> None:
    _varint(out, (field << 3) | wire)


def _len_field(out: bytearray, field: int, payload: bytes) -> None:
    _tag(out, field, 2)
    _varint(out, len(payload))
    out.extend(payload)


def _varint_field(out: bytearray, field: int, v: int) -> None:
    _tag(out, field, 0)
    _varint(out, v)


def _fixed32_field(out: bytearray, field: int, v: int) -> None:
    _tag(out, field, 5)
    out.extend(struct.pack("<I", v))


def _steam_adler(data: bytes) -> int:
    a = 0
    b = 0
    for byte in data:
        a = (a + byte) % 65521
        b = (b + a) % 65521
    return (b << 16) | a


def _make_wire_chunk(plain: bytes, key: bytes):
    compressed = _zstandard.ZstdCompressor(level=3).compress(plain)
    crc = zlib.crc32(compressed) & 0xFFFFFFFF
    frame = b"VSZa" + struct.pack("<I", crc) + compressed
    frame += struct.pack("<I", crc) + struct.pack("<Q", len(plain)) + b"zsv"
    iv = bytes([7] * 16)
    enc_iv = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    enc_iv_bytes = enc_iv.update(iv) + enc_iv.finalize()
    padder = _sym_padding.PKCS7(128).padder()
    padded = padder.update(frame) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    enc_body = enc.update(padded) + enc.finalize()
    return hashlib.sha1(plain).digest(), enc_iv_bytes + enc_body


def _serialize_manifest(files, depot_id: int, gid: int) -> bytes:
    payload = bytearray()
    for name, content, chunks in files:
        mapping = bytearray()
        _len_field(mapping, 1, name.encode())
        _varint_field(mapping, 2, len(content))
        _varint_field(mapping, 3, 0)
        _len_field(mapping, 5, hashlib.sha1(content).digest())
        for cid, adler, clen, offset in chunks:
            chunk = bytearray()
            _len_field(chunk, 1, cid)
            _fixed32_field(chunk, 2, adler)
            _varint_field(chunk, 3, offset)
            _varint_field(chunk, 4, clen)
            _varint_field(chunk, 5, clen)
            _len_field(mapping, 6, bytes(chunk))
        _len_field(payload, 1, bytes(mapping))
    total = sum(len(c) for _n, c, _ch in files)
    metadata = bytearray()
    _varint_field(metadata, 1, depot_id)
    _varint_field(metadata, 2, gid)
    _varint_field(metadata, 5, total)
    _varint_field(metadata, 6, total)
    out = bytearray()
    # V4 payload, metadata and empty signature; the end marker has no length word.
    for magic, section in [
        (0x71F617D0, bytes(payload)),
        (0x1F4812BE, bytes(metadata)),
        (0x1B81B817, b""),
    ]:
        out.extend(struct.pack("<I", magic))
        out.extend(struct.pack("<I", len(section)))
        out.extend(section)
    out.extend(struct.pack("<I", 0x32C415AB))
    return bytes(out)


def _depot_fixture(depot_id: int, gid: int, filename: str, content: bytes):
    key = KEYS[str(depot_id)]
    half = len(content) // 2
    parts = [content[:half], content[half:]]
    chunks = []
    wires = {}
    offset = 0
    for part in parts:
        cid, wire = _make_wire_chunk(part, key)
        chunks.append((cid, _steam_adler(part), len(part), offset))
        wires[cid.hex()] = wire
        offset += len(part)
    manifest = _serialize_manifest([(filename, content, chunks)], depot_id, gid)
    return manifest, wires


class _CDNServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


class _CDNHandler(BaseHTTPRequestHandler):
    routes = {}
    hits = []

    def do_GET(self):
        type(self).hits.append(self.path)
        body = self.routes.get(self.path)
        if body is None:
            # Delay 482's failures so depot 481 deterministically completes
            # first (the engine may cancel in-flight siblings on failure).
            if self.path.startswith("/depot/482/"):
                import time as _time

                _time.sleep(0.75)
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Finalizer(PostInstallMixin, GoldbergMixin, ChmodMixin, SteamlessMixin, QObject):
    """Real PostInstallMixin on a QObject shell (production slot host).

    Only the UI shell (main_window/settings doubles) is faked; every
    finalize write path is production code.
    """

    def __init__(self, game_data, dest_path, main_window):
        QObject.__init__(self)
        self.main_window = main_window
        self.game_data = game_data
        self.download_task = None
        self.is_processing = True
        self.is_cancelling = False
        self._current_active_step = None
        self._job_steps_completed = set()
        self.slssteam_mode_was_active = False
        self.library_mode_was_active = False
        self.current_dest_path = str(dest_path)
        self.current_job = None
        self.current_job_metadata = {"branch": "public", "buildid": "555"}
        self._finalize_error = None
        self._job_failed = False
        self._slscheevo_completed = True
        self._slscheevo_ran = False
        self._slscheevo_error = False
        self._waiting_for_achievements = False
        self.finished = False
        self._finalize_cancel_event = threading.Event()
        self._download_start_time = time.time()
        self._download_end_time = None
        _settings = MagicMock()

        def _value(key, default=None, type=None):
            if default is not None:
                return default
            return False

        _settings.value.side_effect = _value
        self.settings = _settings

    def job_finished(self):
        self.finished = True

    def _stop_speed_monitor(self):
        self.is_awaiting_speed_monitor_stop = False


def _make_finalizer(PostInstallMixin, game_data, dest_path, main_window):
    return _Finalizer(game_data, dest_path, main_window)


class TestOmegaRecoveryE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])
        from managers.db_manager import DatabaseManager

        DatabaseManager._instance = None
        cls.db_manager_cls = DatabaseManager

    @classmethod
    def tearDownClass(cls):
        try:
            inst = cls.db_manager_cls._instance
            if inst is not None and getattr(inst, "conn", None):
                inst.conn.close()
        except Exception:
            pass
        cls.db_manager_cls._instance = None

    def setUp(self):
        from unittest.mock import patch

        # Fixture rejection must not fall back to external manifest providers.
        for name in ("generate_single_manifest", "download_manifest"):
            guard = patch(f"core.morrenus_api.{name}", side_effect=AssertionError(f"unexpected {name}"))
            provider = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(provider.assert_not_called)
        self.server = None
        self.server_thread = None
        self._tmpdir = tempfile.TemporaryDirectory(
            prefix="omega-e2e-case-", dir=_E2E_ROOT
        )
        self.tmp = Path(self._tmpdir.name)
        # Registered immediately: addCleanup runs even when a later
        # setUp step (or the test itself) fails, unlike tearDown.
        self.addCleanup(self._cleanup_case)
        self.lib = self.tmp / "lib"
        (self.lib / "depotcache").mkdir(parents=True)
        self.game_dir = self.lib / "steamapps" / "common" / "E2EGame"
        self.content481 = (b"alpha-depot-content " * 400)
        self.content482 = (b"beta-depot-content--" * 400)
        m481, w481 = _depot_fixture(481, 999, "a.txt", self.content481)
        m482, w482 = _depot_fixture(482, 888, "b.txt", self.content482)
        (self.lib / "depotcache" / "481_999.manifest").write_bytes(m481)
        (self.lib / "depotcache" / "482_888.manifest").write_bytes(m482)
        self.wires481 = {f"/depot/481/chunk/{h}": b for h, b in w481.items()}
        self.wires482 = {f"/depot/482/chunk/{h}": b for h, b in w482.items()}
        _CDNHandler.routes = dict(self.wires481)
        _CDNHandler.hits = []
        self.server = _CDNServer(("127.0.0.1", 0), _CDNHandler)
        # LIFO cleanup order: server stops before the case dir is deleted.
        self.addCleanup(self._stop_server)
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def _stop_server(self):
        server, thread = self.server, self.server_thread
        self.server = None
        self.server_thread = None
        if server is None:
            return
        if thread is not None and thread.is_alive():
            server.shutdown()
        try:
            server.server_close()
        except Exception:
            pass
        if thread is not None:
            thread.join(timeout=5)

    def _cleanup_case(self):
        _make_tree_writable(self.tmp)
        try:
            self._tmpdir.cleanup()
        except Exception:
            pass

    def _new_task(self):
        from core.tasks.omega_download_task import OmegaDownloadTask

        task = OmegaDownloadTask()
        events = {"completed": 0, "error": [], "progress": []}
        task.completed.connect(lambda: events.__setitem__("completed", events["completed"] + 1))
        task.error.connect(lambda e: events.__setitem__("error", events["error"] + [e]))
        task.progress.connect(lambda m: events["progress"].append(str(m)))
        return task, events

    def _run_task(self, game_data, selected, dest=None):
        task, events = self._new_task()
        task.run(game_data, selected, str(dest or self.lib))
        return events

    def _pump_until(self, dummy, timeout=30.0):
        deadline = time.time() + timeout
        while not dummy.finished and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.02)
        self.app.processEvents()
        self.assertTrue(dummy.finished, "production finalizer never finished")

    def test_prep_worker_cleanup_restart_resume_finalize_with_real_db_failure(self):
        from core.omega_resume import (
            build_resume_game_data,
            inspect_omega_job,
            load_finalization_ack,
            load_install_intent,
            load_pending_finalization,
        )
        from managers.finalize.post_install import PostInstallMixin

        # Bundled worker is the unit under test via the capability probe.
        from core.tasks.omega_download_task import _worker_missing_capabilities, find_omega_binary

        binary = find_omega_binary()
        self.assertIsNotNone(binary, "bundled omega_factor required for e2e")
        self.assertEqual(
            _worker_missing_capabilities(binary, ["-intent", "-remaining-only", "-expected-job"]),
            [],
        )

        game_data = {
            "appid": "480",
            "game_name": "E2E Game",
            "source": "Steam",
            "installdir": "E2EGame",
            "buildid": "555",
            "branch": "public",
            "manifests": {"481": "999", "482": "888"},
            "depots": {
                "481": {"key": KEYS["481"].hex(), "size": str(len(self.content481))},
                "482": {"key": KEYS["482"].hex(), "size": str(len(self.content482))},
            },
            "cdn_servers": [f"http://127.0.0.1:{self.port}"],
        }

        # --- Run 1: real prep + real worker; depot 482 CDN 404s -> fail.
        events1 = self._run_task(game_data, ["481", "482"])
        self.assertEqual(events1["completed"], 0, events1["progress"][-5:])
        self.assertEqual(len(events1["error"]), 1, events1["error"])
        self.assertTrue((self.game_dir / "a.txt").is_file(), "depot 481 must be on disk")
        self.assertEqual((self.game_dir / "a.txt").read_bytes(), self.content481)
        self.assertFalse((self.game_dir / "b.txt").exists())

        spec_path = self.game_dir / ".omega" / "job.json"
        spec = json.loads(spec_path.read_text())
        self.assertEqual(spec["install_intent"]["desired_depot_ids"], ["481", "482"])
        # Prep cleanup really deleted the temp manifests the spec points at.
        for entry in spec["request"]["depots"]:
            self.assertFalse(
                Path(entry["manifest_path"]).exists(),
                f"temp manifest should be cleaned: {entry['manifest_path']}",
            )
        # ...but the durable snapshot in ASSella's base manifests exists.
        from utils.helpers import get_base_path

        self.assertTrue((get_base_path() / "manifests" / "481_999.manifest").is_file())
        self.assertTrue((get_base_path() / "manifests" / "482_888.manifest").is_file())

        # --- Restart discovery: only 482 incomplete; 481 durably done.
        key_lookup = lambda _appid: dict(KEYS_HEX)  # noqa: E731
        job = inspect_omega_job(str(self.game_dir), key_lookup=key_lookup)
        self.assertIsNotNone(job, "restart must rediscover the interrupted job")
        self.assertEqual(job.incomplete_depot_ids, ["482"])
        self.assertFalse(job.finalization_only)

        # --- Seed the REAL SQLite DB, then make it read-only BEFORE the
        # resumed completion finalizes (same payload, production slot).
        db = self.db_manager_cls()
        db.upsert_app_info(
            "480",
            {
                "appid": "480",
                "name": "E2E Game",
                "installdir": "E2EGame",
                "buildid": "555",
                "depots": {"481": {"size": "100"}, "482": {"size": "100"}},
            },
        )
        db_path = Path(db.db_path)
        self.assertTrue(db_path.is_file(), f"real sqlite db at {db_path}")

        gm_existing = {"appid": "480", "update_status": "update_available"}
        main_window = MagicMock()
        main_window.job_queue.jobs_completed_count = 0
        main_window.game_manager.get_game.return_value = gm_existing
        main_window._details_dialog = None
        main_window.simplified_terminal = None

        # --- Run 2: bound resume; the SAME payload (no rediscovery to
        # repair IDs) goes straight into the production completion slot.
        _CDNHandler.routes = {**self.wires481, **self.wires482}
        resume_gd, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, ["482"])
        probe = _make_finalizer(PostInstallMixin, resume_gd, self.lib, main_window)
        self.assertFalse(probe._achievements_allowed_for_job())

        try:
            db.conn.close()
        except Exception:
            pass
        self.db_manager_cls._instance = None
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.chmod(db_path, 0o444)
        db_dir = db_path.parent
        os.chmod(db_dir, 0o555)
        db = self.db_manager_cls()
        dummy = None
        try:
            task2, events2 = self._new_task()
            dummy = _make_finalizer(PostInstallMixin, resume_gd, self.lib, main_window)
            dummy.download_task = task2
            task2.completed.connect(dummy._on_download_complete)
            task2.run(resume_gd, ["482"], str(self.lib))
            self.assertEqual(events2["completed"], 1, events2["progress"][-5:] + events2["error"])
            self.assertEqual(events2["error"], [])
            self._pump_until(dummy)
            self.assertTrue(
                getattr(dummy, "_job_failed", False),
                "read-only DB must fail the finalize job",
            )
            self.assertEqual(
                main_window.job_queue.jobs_completed_count,
                0,
                "completed counter must not publish before required writes",
            )
            self.assertEqual(
                gm_existing.get("update_status"),
                "update_available",
                "up-to-date status must not publish before required writes",
            )
            self.assertIsNotNone(
                load_pending_finalization(self.game_dir),
                "marker retained for finalization-only retry",
            )
            self.assertIsNotNone(load_install_intent(self.game_dir))
        finally:
            os.chmod(db_dir, 0o755)
            os.chmod(db_path, 0o644)
        self.assertEqual((self.game_dir / "b.txt").read_bytes(), self.content482)
        self.assertTrue((self.game_dir / ".omega" / "pending-finalization.json").exists())

        # --- DB writable again (reopen: SQLite latches read-only at open).
        # Retry through the production finalization-only dispatch.
        try:
            db.conn.close()
        except Exception:
            pass
        self.db_manager_cls._instance = None
        db = self.db_manager_cls()
        job2 = inspect_omega_job(str(self.game_dir), key_lookup=key_lookup)
        self.assertIsNotNone(job2)
        self.assertTrue(job2.finalization_only)
        fin_gd, fin_selected, _ = build_resume_game_data(job2)
        self.assertEqual(fin_selected, [])
        task3, events3 = self._new_task()
        dummy2 = _make_finalizer(PostInstallMixin, fin_gd, self.lib, main_window)
        dummy2.download_task = task3
        task3.completed.connect(dummy2._on_download_complete)
        task3.run(fin_gd, [], str(self.lib))
        self.assertEqual(events3["completed"], 1, events3["error"])
        self._pump_until(dummy2)
        self.assertFalse(getattr(dummy2, "_job_failed", False))
        self.assertEqual(main_window.job_queue.jobs_completed_count, 1)
        self.assertIsNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_install_intent(self.game_dir))

        ack = load_finalization_ack(self.game_dir)
        self.assertIsNotNone(ack, "durable ack must survive sidecar cleanup")
        spec_after = json.loads(spec_path.read_text())
        self.assertEqual(ack["worker_job_id"], spec_after["job_id"])
        self.assertEqual(ack["intent_id"], spec_after["install_intent"]["intent_id"])

        # Embedded intent + completed journal remain, yet discovery is
        # suppressed by the ack: no infinite finalization-only loop.
        self.assertIsNone(inspect_omega_job(str(self.game_dir), key_lookup=key_lookup))

        # DB really recorded the merged full-intent depots.
        info = db.get_app_info("480", bypass_expiration=True) or {}
        self.assertEqual(set((info.get("depots") or {}).keys()) & {"481", "482"}, {"481", "482"})

    def test_worker_completion_ack_refusal_blocks_success_then_retry_succeeds(self):
        """Real Rust completion + injected ack refusal (blocker A).

        The worker transaction must run its required writes on the
        finalize worker thread under the lease, attempt the durable
        ack, and on refusal finish FAILED with no completed-counter /
        up-to-date publication and the recovery marker retained. The
        unpatched finalization-only retry then succeeds and acks.
        """
        from core.omega_resume import (
            build_resume_game_data,
            inspect_omega_job,
            load_finalization_ack,
            load_pending_finalization,
        )
        from managers.finalize.post_install import PostInstallMixin
        from unittest.mock import patch as _patch

        game_data = {
            "appid": "480",
            "game_name": "E2E Game",
            "source": "Steam",
            "installdir": "E2EGame",
            "buildid": "555",
            "branch": "public",
            "manifests": {"481": "999", "482": "888"},
            "depots": {
                "481": {"key": KEYS["481"].hex(), "size": str(len(self.content481))},
                "482": {"key": KEYS["482"].hex(), "size": str(len(self.content482))},
            },
            "cdn_servers": [f"http://127.0.0.1:{self.port}"],
        }
        events1 = self._run_task(game_data, ["481", "482"])
        self.assertEqual(events1["completed"], 0, events1["progress"][-5:])
        self.assertEqual(len(events1["error"]), 1, events1["error"])

        key_lookup = lambda _appid: dict(KEYS_HEX)  # noqa: E731
        job = inspect_omega_job(str(self.game_dir), key_lookup=key_lookup)
        self.assertIsNotNone(job)
        self.assertEqual(job.incomplete_depot_ids, ["482"])

        db = self.db_manager_cls()
        db.upsert_app_info(
            "480",
            {
                "appid": "480",
                "name": "E2E Game",
                "installdir": "E2EGame",
                "buildid": "555",
                "depots": {"481": {"size": "100"}, "482": {"size": "100"}},
            },
        )
        gm_existing = {"appid": "480", "update_status": "update_available"}
        main_window = MagicMock()
        main_window.job_queue.jobs_completed_count = 0
        main_window.game_manager.get_game.return_value = gm_existing
        main_window._details_dialog = None
        main_window.simplified_terminal = None

        _CDNHandler.routes = {**self.wires481, **self.wires482}
        resume_gd, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, ["482"])

        main_ident = threading.get_ident()
        ack_calls = []

        def _refusing_ack(output_dir, intent_id, worker_job_id):
            ack_calls.append(threading.get_ident())
            return False

        task2, events2 = self._new_task()
        dummy = _make_finalizer(PostInstallMixin, resume_gd, self.lib, main_window)
        dummy.download_task = task2
        task2.completed.connect(dummy._on_download_complete)
        with _patch("core.omega_resume.write_finalization_ack", _refusing_ack):
            task2.run(resume_gd, ["482"], str(self.lib))
            self.assertEqual(events2["completed"], 1, events2["progress"][-5:] + events2["error"])
            self._pump_until(dummy)

        # Ack refusal: job failed, nothing published, recovery retained.
        self.assertTrue(
            getattr(dummy, "_job_failed", False),
            "ack refusal must fail the production completion job",
        )
        self.assertEqual(main_window.job_queue.jobs_completed_count, 0)
        self.assertEqual(gm_existing.get("update_status"), "update_available")
        self.assertEqual(len(ack_calls), 1)
        self.assertNotEqual(ack_calls[0], main_ident, "ack must run on the worker thread")
        self.assertIsNotNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(load_finalization_ack(self.game_dir))
        self.assertEqual((self.game_dir / "b.txt").read_bytes(), self.content482)

        # Unpatched finalization-only retry succeeds and acks durably.
        job2 = inspect_omega_job(str(self.game_dir), key_lookup=key_lookup)
        self.assertIsNotNone(job2)
        self.assertTrue(job2.finalization_only)
        fin_gd, fin_selected, _ = build_resume_game_data(job2)
        self.assertEqual(fin_selected, [])
        task3, events3 = self._new_task()
        dummy2 = _make_finalizer(PostInstallMixin, fin_gd, self.lib, main_window)
        dummy2.download_task = task3
        task3.completed.connect(dummy2._on_download_complete)
        task3.run(fin_gd, [], str(self.lib))
        self.assertEqual(events3["completed"], 1, events3["error"])
        self._pump_until(dummy2)
        self.assertFalse(getattr(dummy2, "_job_failed", False))
        self.assertEqual(main_window.job_queue.jobs_completed_count, 1)
        self.assertIsNotNone(load_finalization_ack(self.game_dir))
        self.assertIsNone(load_pending_finalization(self.game_dir))
        self.assertIsNone(inspect_omega_job(str(self.game_dir), key_lookup=key_lookup))

    def test_fresh_required_explicit_direct_sticky_then_resume_cancel(self):
        # Fresh required job + explicit Direct consent is PER-ATTEMPT: the
        # real worker runs depot 481 direct (it would reject a sticky
        # proxy_required intent with no proxy and no consent flag), yet
        # the saved spec/intent keep proxy_required sticky with no URL.
        # A later resume must route or re-consent - here the prompt is
        # cancelled, so it must fail before prep/launch with zero
        # additional CDN requests.
        from unittest.mock import patch

        from core.omega_resume import (
            build_resume_game_data,
            inspect_omega_job,
            load_install_intent,
        )
        from core.tasks.download_depots_task import DownloadDepotsTask

        class _StealthOffSettings:
            def value(self, _key, default=None, type=None):
                if type is bool:
                    return bool(default)
                return default

        stealth_off = _StealthOffSettings()
        game_data = {
            "appid": "480",
            "game_name": "E2E Game",
            "source": "Steam",
            "installdir": "E2EGame",
            "buildid": "555",
            "branch": "public",
            "manifests": {"481": "999", "482": "888"},
            "depots": {
                "481": {"key": KEYS["481"].hex(), "size": str(len(self.content481))},
                "482": {"key": KEYS["482"].hex(), "size": str(len(self.content482))},
            },
            "cdn_servers": [f"http://127.0.0.1:{self.port}"],
            "_require_proxy": True,
        }

        # --- Run 1: fresh, stealth OFF, user explicitly chooses Direct.
        with patch("utils.settings.get_settings", return_value=stealth_off), \
             patch(
                 "core.tasks.download_depots_task.get_settings",
                 return_value=stealth_off,
             ), \
             patch(
                 "utils.kuroko.prompt_stealth_fallback",
                 return_value="direct",
             ) as prompt1:
            events1 = self._run_task(game_data, ["481", "482"])
        self.assertEqual(prompt1.call_args.kwargs.get("on_timeout"), "cancel")
        self.assertEqual(events1["completed"], 0, events1["progress"][-5:])
        self.assertEqual(len(events1["error"]), 1, events1["error"])
        # The consented direct attempt really ran: depot 481 completed.
        self.assertEqual((self.game_dir / "a.txt").read_bytes(), self.content481)
        self.assertFalse((self.game_dir / "b.txt").exists())

        # Sticky requirement survived the consented attempt: staged intent
        # AND worker-persisted spec both require a proxy, with no URL.
        intent = load_install_intent(self.game_dir)
        self.assertIsNotNone(intent)
        self.assertTrue(intent["proxy_required"])
        spec = json.loads((self.game_dir / ".omega" / "job.json").read_text())
        self.assertTrue(spec["install_intent"]["proxy_required"])
        self.assertIs(spec["request"]["proxy_required"], True)
        self.assertFalse(spec["request"].get("proxy"))
        key_lookup = lambda _appid: dict(KEYS_HEX)  # noqa: E731
        job = inspect_omega_job(str(self.game_dir), key_lookup=key_lookup)
        self.assertIsNotNone(job, "interrupted consented-direct job must rediscover")
        self.assertEqual(job.incomplete_depot_ids, ["482"])
        self.assertTrue(job.proxy_present)

        # --- Run 2 (restart): resume must re-consent; cancel = fail
        # closed before prep, worker launch, or any further CDN request.
        resume_gd, selected, _dest = build_resume_game_data(job)
        self.assertEqual(selected, ["482"])
        self.assertTrue(resume_gd.get("_omega_resume_proxy_required"))
        hits_before = len(_CDNHandler.hits)
        prep_calls = []
        with patch("utils.settings.get_settings", return_value=stealth_off), \
             patch(
                 "core.tasks.download_depots_task.get_settings",
                 return_value=stealth_off,
             ), \
             patch(
                 "utils.kuroko.prompt_stealth_fallback",
                 return_value="cancel",
             ) as prompt2, \
             patch.object(
                 DownloadDepotsTask,
                 "_prepare_downloads",
                 lambda _s, *a, **k: prep_calls.append(k),
             ):
            events2 = self._run_task(resume_gd, ["482"])
        self.assertEqual(prompt2.call_count, 1)
        self.assertEqual(prompt2.call_args.kwargs.get("on_timeout"), "cancel")
        self.assertEqual(prep_calls, [])
        self.assertEqual(len(_CDNHandler.hits), hits_before)
        self.assertEqual(events2["completed"], 0, events2["progress"][-5:])
        self.assertEqual(len(events2["error"]), 1, events2["error"])
        self.assertFalse((self.game_dir / "b.txt").exists())

    def test_custom_standalone_registered_and_discovered_without_db_row(self):
        from core.omega_resume import (
            build_resume_game_data,
            inspect_omega_job,
            load_finalization_ack,
            registered_recovery_dirs,
            scan_incomplete_omega_jobs,
        )

        custom_root = self.tmp / "custom"
        (custom_root / "depotcache").mkdir(parents=True)
        for fname in ("481_999.manifest", "482_888.manifest"):
            (custom_root / "depotcache" / fname).write_bytes(
                (self.lib / "depotcache" / fname).read_bytes()
            )
        gd = {
            "appid": "480",
            "game_name": "Standalone E2E",
            "source": "Standalone",
            "is_standalone": True,
            "installdir": "E2EStandalone",
            "buildid": "555",
            "branch": "public",
            "manifests": {"481": "999", "482": "888"},
            "depots": {
                "481": {"key": KEYS["481"].hex(), "size": str(len(self.content481))},
                "482": {"key": KEYS["482"].hex(), "size": str(len(self.content482))},
            },
            "cdn_servers": [f"http://127.0.0.1:{self.port}"],
        }
        events1 = self._run_task(gd, ["481", "482"], dest=custom_root)
        self.assertEqual(events1["completed"], 0)
        self.assertEqual(len(events1["error"]), 1)
        self.assertEqual((custom_root / "a.txt").read_bytes(), self.content481)

        # Registered pre-launch in settings; NO installed DB row exists.
        self.assertIn(os.path.normpath(str(custom_root)), registered_recovery_dirs())
        self.assertIsNone(self.db_manager_cls().get_standalone_game("480"))

        key_lookup = lambda _a: dict(KEYS_HEX)  # noqa: E731
        found = [
            j for j in scan_incomplete_omega_jobs(
                steam_libraries=[], games=[], key_lookup=key_lookup
            )
            if os.path.normpath(j.output_dir) == os.path.normpath(str(custom_root))
        ]
        self.assertTrue(found, "standalone job must be discovered without a DB row")
        self.assertEqual(found[0].incomplete_depot_ids, ["482"])

        # Resume + production-slot finalize registers the standalone row.
        _CDNHandler.routes = {**self.wires481, **self.wires482}
        resume_gd, selected, _ = build_resume_game_data(found[0])
        self.assertEqual(selected, ["482"])
        main_window = MagicMock()
        main_window.job_queue.jobs_completed_count = 0
        main_window.game_manager.get_game.return_value = {"appid": "480"}
        main_window._details_dialog = None
        main_window.simplified_terminal = None
        task2, events2 = self._new_task()
        dummy = _make_finalizer(PostInstallMixin, resume_gd, custom_root, main_window)
        dummy.download_task = task2
        task2.completed.connect(dummy._on_download_complete)
        task2.run(resume_gd, ["482"], str(custom_root))
        self.assertEqual(events2["completed"], 1, events2["error"])
        self._pump_until(dummy)
        self.assertFalse(getattr(dummy, "_job_failed", False), events2["progress"][-5:])
        row = self.db_manager_cls().get_standalone_game("480")
        self.assertIsNotNone(row, "standalone record must be registered at finalize")
        self.assertEqual(os.path.normpath(row["install_path"]), os.path.normpath(str(custom_root)))
        self.assertEqual((custom_root / "b.txt").read_bytes(), self.content482)
        self.assertIsNotNone(load_finalization_ack(custom_root))
        self.assertNotIn(os.path.normpath(str(custom_root)), registered_recovery_dirs())
        self.assertIsNone(inspect_omega_job(str(custom_root), key_lookup=key_lookup))

KEYS_HEX = {did: key.hex() for did, key in KEYS.items()}


if __name__ == "__main__":
    unittest.main(verbosity=2)
