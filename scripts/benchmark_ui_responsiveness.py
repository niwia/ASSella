#!/usr/bin/env python3
"""Offline offscreen UI-responsiveness benchmark for ASSella (Stage 2).

Repeatable, hermetic measurement of the GUI paths Stage 2 touches:

* real ``MainWindow`` first show (cold construction) and warm re-show,
* ``GameDetailsDialogV2`` construction/show,
* ``GameLibraryDialog`` (Library) construction/show,
* ``SettingsDialog`` construction/show and close (the save path),
* a synthetic drop-packaging phase (directory of loose ``.lua``/``.manifest``
  files dropped on the main window; the zip-confirm dialog is faked to
  auto-reject so no import or network inspection happens),
* a WebUI service-button phase (``systemctl`` faked with a delayed stub),
* heartbeat stalls (a 25 ms ``QTimer`` whose tick gaps expose GUI-thread
  blocking), plus CPU/RSS sampled idle and under synthetic active load.

External effects are disabled in-process, not by an OS sandbox:

* ``HOME``/``XDG_*``/``TMPDIR`` are forced under ``.test_custom_work/`` (an
  explicit sandbox from the environment is honoured, otherwise one is
  created for this run) and a minimal fake Steam library fixture is seeded
  there, so no real ``~/.config``/Steam data is touched;
* ``subprocess.run``/``Popen`` are replaced with recording fakes,
  ``urllib.request.urlopen`` and ``socket.create_connection`` raise;
* the known boot-time network/subprocess callers (SLS binary check, boot
  config check, plugin maintenance, Denuvo/ProtonDB prefetches, SteamDB
  warm-up, tool-update and Hubcap-stat refreshes, periodic update checks)
  are patched to no-ops on their defining modules/classes.

Run it against a baseline checkout by archiving the commit, copying this
script into the copy, and pointing ``PYTHONPATH`` at the copy's ``src``::

    mkdir -p .test_custom_work/baseline-<rev>
    git archive <rev> | tar -x -C .test_custom_work/baseline-<rev>
    cp scripts/benchmark_ui_responsiveness.py \
        .test_custom_work/baseline-<rev>/scripts/
    PYTHONPATH=.test_custom_work/baseline-<rev>/src \
    QT_QPA_PLATFORM=offscreen \
    HOME=$PWD/.test_custom_work/bench-home XDG_CONFIG_HOME=... \
    XDG_DATA_HOME=... XDG_CACHE_HOME=... XDG_RUNTIME_DIR=... TMPDIR=... \
        python3 .test_custom_work/baseline-<rev>/scripts/benchmark_ui_responsiveness.py \
        --label baseline-<rev> --out .test_custom_work/bench-baseline.json

Limitations (also emitted in the JSON ``limitations`` field):

* offscreen platform: no real compositor/paint scheduling;
* ``MainWindow`` is constructed directly (not via ``src/main.py``), so
  single-instance IPC, config backup and theme/font setup are excluded;
* "cold" first show is the first construction in-process (imports are
  measured separately); "warm" is a hide/show cycle of the same instance;
* patches are in-process Python seams -- native code reached through an
  unpatched caller (e.g. ``curl_cffi`` via libcurl) would bypass the
  ``socket`` stub, which is why the known callers are patched instead;
* the Steam fixture is a minimal empty library plus one fake ACF game;
* timing values are reported as-is: this script makes no pass/fail timing
  assertions, compare runs on the same machine instead.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
WORK_ROOT = ROOT / ".test_custom_work"


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, RuntimeError):
        return False


def _ensure_sandbox(label: str) -> Path:
    """Force HOME/XDG/TMPDIR under .test_custom_work before any app import."""
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    home = Path(os.environ.get("HOME") or "")
    if home and _is_under(home, WORK_ROOT):
        sandbox = WORK_ROOT / f"bench-{label}-{os.getpid()}"
        sandbox.mkdir(parents=True, exist_ok=True)
    else:
        sandbox = WORK_ROOT / f"bench-{label}-{os.getpid()}"
        home = sandbox / "home"
        os.environ["HOME"] = str(home)
        os.environ["XDG_CONFIG_HOME"] = str(home / ".config")
        os.environ["XDG_DATA_HOME"] = str(home / ".local" / "share")
        os.environ["XDG_CACHE_HOME"] = str(home / ".cache")
    for name, default in (
        ("XDG_RUNTIME_DIR", sandbox / "runtime"),
        ("TMPDIR", sandbox / "tmp"),
    ):
        value = Path(os.environ.get(name) or "")
        if not value or not _is_under(value, WORK_ROOT):
            os.environ[name] = str(default)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    runtime.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(runtime, 0o700)
    except OSError:
        pass
    for sub in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR"):
        Path(os.environ[sub]).mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return sandbox


def _seed_steam_fixture(home: Path) -> Path:
    """Minimal fake Steam library: one libraryfolders entry + one ACF game."""
    lib = home / "fake-steam-library"
    steamapps = lib / "steamapps"
    (steamapps / "common" / "BenchGame").mkdir(parents=True, exist_ok=True)
    (steamapps / "common" / "BenchGame" / "bench.exe").write_bytes(b"fake")
    acf = steamapps / "appmanifest_480.acf"
    acf.write_text(
        '"AppState"\n{\n\t"appid"\t\t"480"\n\t"name"\t\t"Spacewar"\n'
        '\t"installdir"\t\t"BenchGame"\n\t"StateFlags"\t\t"4"\n}\n'
    )
    steam_root = home / ".steam" / "steam"
    steam_root.mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps").mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n\t"0"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n}\n' % lib
    )
    local_steam = home / ".local" / "share" / "Steam"
    local_steam.mkdir(parents=True, exist_ok=True)
    return lib


# --------------------------------------------------------------------------
# Offline guards


class _ExternalCalls:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.examples: dict[str, list[str]] = {}

    def record(self, kind: str, detail: str) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        bucket = self.examples.setdefault(kind, [])
        if len(bucket) < 5:
            bucket.append(detail)


def _install_offline_guards(calls: _ExternalCalls) -> list[str]:
    notes: list[str] = []

    def _patch(obj, name, replacement, note):
        try:
            setattr(obj, name, replacement)
            notes.append(note)
        except Exception as exc:  # a failed patch must be visible, not silent
            notes.append(f"patch failed {note}: {exc}")

    # Whole-process Python seams.
    def _fake_run(cmd, *args, **kwargs):
        calls.record("subprocess.run", " ".join(str(c) for c in (cmd or [])[:3]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    class _FakePopen:
        def __init__(self, cmd, *args, **kwargs):
            calls.record("subprocess.Popen", " ".join(str(c) for c in (cmd or [])[:3]))
            self.args = cmd
            self.returncode = 0
            self.pid = 0
            import io

            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

        def communicate(self, input=None, timeout=None):
            return b"", b""

        def kill(self):
            pass

        def terminate(self):
            pass

    _patch(subprocess, "run", _fake_run, "subprocess.run recording fake")
    _patch(subprocess, "Popen", _FakePopen, "subprocess.Popen recording fake")

    import socket
    import urllib.request

    def _blocked_urlopen(*args, **kwargs):
        calls.record("urllib.urlopen", str(args[0])[:120] if args else "")
        raise OSError("offline benchmark: network disabled")

    def _blocked_create_connection(*args, **kwargs):
        calls.record("socket.create_connection", str(args[0])[:120] if args else "")
        raise OSError("offline benchmark: network disabled")

    _patch(urllib.request, "urlopen", _blocked_urlopen, "urllib.request.urlopen raises")
    _patch(socket, "create_connection", _blocked_create_connection, "socket.create_connection raises")

    def _noop(name):
        def _fn(*args, **kwargs):
            calls.record("patched-noop", name)
            return None

        return _fn

    # Boot-time callers imported lazily by MainWindow.__init__.
    for mod_name, attr, ret in (
        ("utils.slssteam_integration", "check_slssteam_binary_is_latest", None),
        ("utils.assfixer", "run_boot_config_check", None),
        ("core.ini_parser", "parse_depots_ini", {}),
        ("utils.plugin_manager", "plan_plugin_maintenance", []),
        ("core.ratings", "sync_denuvo_cache_and_config", None),
        ("core.ratings", "prefetch_protondb_for_appids", None),
        ("utils.kuroko", "warmup_stealth_proxy_async", None),
    ):
        try:
            module = __import__(mod_name, fromlist=[attr])

            def _make(a=attr, r=ret):
                def _fn(*args, **kwargs):
                    calls.record("patched-noop", a)
                    return r

                return _fn

            _patch(module, attr, _make(), f"{mod_name}.{attr} no-op")
        except Exception as exc:
            notes.append(f"guard import failed {mod_name}.{attr}: {exc}")

    try:
        from utils.image_fetcher import ImageFetcher

        _patch(
            ImageFetcher,
            "cleanup_uninstalled_cache",
            staticmethod(lambda *a, **k: calls.record("patched-noop", "ImageFetcher.cleanup")),
            "ImageFetcher.cleanup_uninstalled_cache no-op",
        )
    except Exception as exc:
        notes.append(f"guard import failed ImageFetcher: {exc}")

    # MainWindow boot/network entry points (bound at construction time).
    try:
        from ui.main_window import MainWindow

        for method in (
            "check_tool_updates",
            "refresh_hubcap_stats",
            "check_steamdb_status",
            "_start_cef_store_injector",
            "_check_legacy_plugins_startup",
            "_show_canary_welcome",
            "_on_update_timer_timeout",
        ):
            def _make(m=method):
                def _fn(self, *args, **kwargs):
                    calls.record("patched-noop", m)

                return _fn

            _patch(MainWindow, method, _make(), f"MainWindow.{method} no-op")
    except Exception as exc:
        notes.append(f"guard import failed MainWindow methods: {exc}")

    try:
        from managers.game_manager import GameManager

        def _no_update_check(self, *args, **kwargs):
            calls.record("patched-noop", "GameManager.check_game_updates_async")

        _patch(GameManager, "check_game_updates_async", _no_update_check,
               "GameManager.check_game_updates_async no-op")
    except Exception as exc:
        notes.append(f"guard import failed GameManager: {exc}")
    return notes


# --------------------------------------------------------------------------
# Measurement helpers


def pump_until(app, predicate, timeout: float = 10.0, interval: float = 0.005) -> bool:
    """Heavy wait/claim helper: pump the Qt loop until predicate() or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        app.processEvents()
        time.sleep(interval)
    app.processEvents()
    return bool(predicate())


class Heartbeat:
    """25 ms QTimer recording tick times; gaps expose GUI-thread blocking."""

    def __init__(self, app):
        from PyQt6.QtCore import QTimer

        self.ticks: list[float] = []
        self.timer = QTimer()
        self.timer.setInterval(25)
        self.timer.timeout.connect(lambda: self.ticks.append(time.monotonic()))
        self.app = app

    def start(self):
        self.ticks = [time.monotonic()]
        self.timer.start()

    def stop(self) -> dict:
        self.timer.stop()
        marks = self.ticks + [time.monotonic()]
        # Only gaps between consecutive recorded marks inside the window.
        gaps = [(b - a) * 1000.0 for a, b in zip(marks, marks[1:])]
        return {
            "ticks": max(0, len(marks) - 2),
            "duration_ms": round((marks[-1] - marks[0]) * 1000.0, 1),
            "max_gap_ms": round(max(gaps), 1) if gaps else 0.0,
            "stalls_over_250ms": sum(1 for g in gaps if g > 250.0),
        }


def _cpu_seconds() -> float:
    import resource

    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


def _rss_kb() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def _pump_for(app, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _phase(name: str, fn, results: dict, heartbeat: Heartbeat) -> None:
    heartbeat.start()
    start = time.monotonic()
    entry: dict = {}
    try:
        entry = fn() or {}
        entry["ok"] = True
    except Exception as exc:  # record and continue: one bad phase != aborted run
        import traceback

        entry = {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                 "traceback_tail": traceback.format_exc()[-1500:]}
    entry["elapsed_ms"] = round((time.monotonic() - start) * 1000.0, 1)
    entry["heartbeat"] = heartbeat.stop()
    results[name] = entry


# --------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="run")
    parser.add_argument("--out", default="")
    parser.add_argument("--warm-repeats", type=int, default=3)
    parser.add_argument("--drop-files", type=int, default=40)
    args = parser.parse_args(argv)

    sandbox = _ensure_sandbox(args.label)
    home = Path(os.environ["HOME"])
    _seed_steam_fixture(home)
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))

    from PyQt6.QtWidgets import QApplication

    app = QApplication([])

    import logging

    stall_lines: list[str] = []

    class _StallCapture(logging.Handler):
        def emit(self, record):
            msg = record.getMessage()
            if "stalled for" in msg:
                stall_lines.append(msg)

    logging.getLogger().addHandler(_StallCapture(level=logging.WARNING))

    calls = _ExternalCalls()
    phases: dict[str, dict] = {}
    heartbeat = Heartbeat(app)
    extra: dict = {}

    def _cold_import():
        t0 = time.monotonic()
        import ui.main_window  # noqa: F401

        return {"import_ms": round((time.monotonic() - t0) * 1000.0, 1)}

    _phase("cold_import_mainwindow_module", _cold_import, phases, heartbeat)

    guard_notes = _install_offline_guards(calls)
    extra["guard_notes"] = guard_notes

    # Hermetic settings before construction: no boot update storm, no web
    # server, no welcome slideshow, no periodic timer.
    from utils.settings import get_settings

    settings = get_settings()
    for key, value in (
        ("check_updates_on_boot", False),
        ("enable_remote_web_ui", False),
        ("canary_welcome_seen", True),
        ("denuvo_config_cleaned_v255", True),
        ("atom_hubcap_sync_enabled", False),
        ("update_check_interval_minutes", 0),
        ("has_prompted_experimental", True),
        ("enable_workshop_downloader", False),
    ):
        settings.setValue(key, value)
    settings.sync()

    from ui.main_window import MainWindow

    holder: dict = {}

    def _cold_show():
        window = MainWindow()
        holder["window"] = window
        window.show()
        pump_until(app, lambda: window.isVisible(), timeout=5.0)
        app.processEvents()
        return {"visible": bool(window.isVisible()), "rss_kb": _rss_kb()}

    _phase("mainwindow_cold_show", _cold_show, phases, heartbeat)
    window = holder.get("window")

    if window is not None:
        def _warm_reshow():
            samples = []
            for _ in range(max(1, args.warm_repeats)):
                window.hide()
                app.processEvents()
                t0 = time.monotonic()
                window.show()
                pump_until(app, lambda: window.isVisible(), timeout=5.0)
                samples.append(round((time.monotonic() - t0) * 1000.0, 1))
            return {"samples_ms": samples,
                    "median_ms": round(statistics.median(samples), 1)}

        _phase("mainwindow_warm_reshow", _warm_reshow, phases, heartbeat)

        def _game_details():
            from ui.dialogs.gamelibrary_v2 import GameDetailsDialogV2

            dlg = GameDetailsDialogV2(
                window,
                {"appid": "480", "game_name": "Spacewar (Benchmark Fixture)",
                 "buildid": "123456", "size_on_disk": 1024 * 1024},
            )
            holder["details"] = dlg
            dlg.show()
            app.processEvents()
            visible = dlg.isVisible()
            dlg.close()
            pump_until(app, lambda: not dlg.isVisible(), timeout=5.0)
            return {"visible_after_show": bool(visible)}

        _phase("game_details_dialog", _game_details, phases, heartbeat)

        def _library():
            from ui.dialogs.gamelibrary import GameLibraryDialog

            dlg = GameLibraryDialog(window)
            holder["library"] = dlg
            t0 = time.monotonic()
            dlg.show()
            app.processEvents()
            shown = dlg.isVisible()
            show_ms = round((time.monotonic() - t0) * 1000.0, 1)
            dlg.close()
            pump_until(app, lambda: not dlg.isVisible(), timeout=5.0)
            return {"visible_after_show": bool(shown), "show_only_ms": show_ms}

        _phase("library_dialog", _library, phases, heartbeat)

        def _settings_close():
            from ui.dialogs.settings import SettingsDialog

            dlg = SettingsDialog(window)
            holder["settings"] = dlg
            dlg.show()
            app.processEvents()
            shown = dlg.isVisible()
            t0 = time.monotonic()
            dlg.close()  # closeEvent -> accept() -> save-all path
            app.processEvents()
            close_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return {"visible_after_show": bool(shown), "close_only_ms": close_ms}

        _phase("settings_open_close", _settings_close, phases, heartbeat)

        def _idle_cpu():
            pump_until(app, lambda: False, timeout=0.3)  # settle
            start_cpu, start_wall = _cpu_seconds(), time.monotonic()
            _pump_for(app, 1.0)
            wall = time.monotonic() - start_wall
            return {
                "cpu_percent": round((_cpu_seconds() - start_cpu) / wall * 100.0, 2),
                "window_s": round(wall, 2),
                "rss_kb": _rss_kb(),
            }

        _phase("idle_cpu_rss_1s", _idle_cpu, phases, heartbeat)

        def _active_cpu():
            from utils.task_runner import TaskRunner

            runner = TaskRunner()

            def _spin():
                deadline = time.monotonic() + 1.0
                total = 0
                while time.monotonic() < deadline:
                    total += sum(range(1000))
                return total

            runner.run(_spin)
            start_cpu, start_wall = _cpu_seconds(), time.monotonic()
            _pump_for(app, 1.2)
            pump_until(app, lambda: not runner.is_running(), timeout=5.0)
            wall = time.monotonic() - start_wall
            return {
                "cpu_percent": round((_cpu_seconds() - start_cpu) / wall * 100.0, 2),
                "window_s": round(wall, 2),
                "rss_kb": _rss_kb(),
            }

        _phase("active_cpu_rss_1s_synthetic_spin", _active_cpu, phases, heartbeat)

        def _drop_packaging():
            from PyQt6.QtCore import QMimeData, QUrl
            from PyQt6.QtWidgets import QDialog

            import ui.dialogs.zip_confirm_dialog as zip_mod

            drop_dir = Path(os.environ["TMPDIR"]) / "benchmark-drop-fixture"
            (drop_dir / "sub").mkdir(parents=True, exist_ok=True)
            payload = ("-- Benchmark Fixture\n" + "addappid(480)\n") * 200
            for i in range(args.drop_files):
                (drop_dir / f"bench_{i}.lua").write_text(payload)
            for i in range(5):
                (drop_dir / "sub" / f"bench_{i}.manifest").write_bytes(b"fake" * 256)

            seen: dict = {"execs": 0, "zip_paths": [], "existed_at_exec": []}
            real_cls = zip_mod.ZipImportConfirmationDialog

            class _FakeConfirm:
                def __init__(self, parent=None, zip_path="", accent_color=None, **kw):
                    self.zip_path = zip_path

                def exec(self):
                    seen["execs"] += 1
                    seen["zip_paths"].append(self.zip_path)
                    seen["existed_at_exec"].append(Path(self.zip_path).exists())
                    return QDialog.DialogCode.Rejected

                def get_metadata(self):
                    return {}

            zip_mod.ZipImportConfirmationDialog = _FakeConfirm
            try:
                mime = QMimeData()
                mime.setUrls([QUrl.fromLocalFile(str(drop_dir))])

                class _FakeEvent:
                    def mimeData(self):
                        return mime

                t0 = time.monotonic()
                window.dropEvent(_FakeEvent())
                call_ms = round((time.monotonic() - t0) * 1000.0, 1)
                finished = pump_until(app, lambda: seen["execs"] >= 1, timeout=15.0)

                def _temp_cleaned():
                    return all(
                        Path(p).exists() is False
                        for p in seen["zip_paths"]
                        if "benchmark" not in p or True
                    ) if seen["zip_paths"] else False

                # Cancel-path temp cleanup finishes asynchronously on the
                # fixed code; on the baseline the temp file simply stays
                # (recorded, then removed by this harness below).
                pump_until(app, _temp_cleaned, timeout=5.0)
                cleaned = _temp_cleaned() if seen["zip_paths"] else False
                for p in seen["zip_paths"]:
                    try:
                        Path(p).unlink(missing_ok=True)
                    except OSError:
                        pass
                return {
                    "dropEvent_call_ms": call_ms,
                    "confirm_dialog_shown": bool(finished),
                    "temp_zip_cleaned_by_app": bool(cleaned),
                    "zip_existed_at_confirm": seen["existed_at_exec"],
                    "fixture_files": args.drop_files + 5,
                }
            finally:
                zip_mod.ZipImportConfirmationDialog = real_cls

        _phase("drop_packaging_dir", _drop_packaging, phases, heartbeat)

        def _webui_service():
            import ui.dialogs.settings_tabs.webui_tab as webui_tab
            from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

            done = {"value": False}
            real_run = subprocess.run

            def _delayed_run(cmd, *a, **kw):
                time.sleep(0.5)
                done["value"] = True
                return subprocess.CompletedProcess(cmd, 0, "", "")

            webui_tab.subprocess.run = _delayed_run
            webui_tab.get_service_status = lambda: "running"
            webui_tab.is_service_enabled = lambda: True
            dlg = QWidget(window)
            dlg.main_window = window
            dlg.service_status_label = QLabel("Checking...", dlg)
            dlg.service_boot_label = QLabel("Checking...", dlg)
            dlg.start_service_btn = QPushButton("Start Service", dlg)
            dlg.stop_service_btn = QPushButton("Stop Service", dlg)
            dlg.enable_boot_btn = QPushButton("Enable on Boot", dlg)
            dlg.disable_boot_btn = QPushButton("Disable on Boot", dlg)
            holder["webui_fake_dialog"] = dlg
            try:
                t0 = time.monotonic()
                webui_tab.start_service(dlg)
                call_ms = round((time.monotonic() - t0) * 1000.0, 1)
                applied = pump_until(
                    app,
                    lambda: done["value"] and not dlg.start_service_btn.isEnabled(),
                    timeout=10.0,
                )
                return {
                    "start_service_call_ms": call_ms,
                    "status_applied": bool(applied),
                    "fake_systemctl_delay_s": 0.5,
                }
            finally:
                webui_tab.subprocess.run = real_run

        _phase("webui_service_button_delayed_systemctl", _webui_service, phases, heartbeat)

    extra["rss_kb_final"] = _rss_kb()
    extra["cpu_seconds_total"] = round(_cpu_seconds(), 2)
    extra["gui_stall_log_lines"] = stall_lines[:10]
    extra["blocked_external_calls"] = {
        "counts": calls.counts,
        "examples": calls.examples,
    }
    report = {
        "label": args.label,
        "sandbox": str(sandbox),
        "platform": sys.platform,
        "qt_platform": os.environ.get("QT_QPA_PLATFORM"),
        "phases": phases,
        "extra": extra,
        "limitations": [
            "Offscreen Qt platform: no real compositor/paint scheduling.",
            "MainWindow constructed directly, bypassing src/main.py startup "
            "(no single-instance IPC, config backup, or theme/font setup).",
            "Cold = first in-process MainWindow construction (module import "
            "timed separately); warm = hide/show cycles of the same instance.",
            "External effects disabled by in-process Python patches "
            "(subprocess/urllib/socket seams + named boot callers as no-ops); "
            "native code via an unpatched path would bypass the socket stub.",
            "Steam fixture is a minimal fake library (one ACF game) under the "
            "sandbox HOME; library scan runs against it for real.",
            "Dialog network fetches are patched out, so dialog timings are "
            "local construction/show/close costs only.",
            "Active CPU phase is a synthetic 1s worker-thread spin; idle and "
            "active windows are ~1s getrusage samples, RSS is Linux VmRSS.",
            "No timing assertions: values are reported for same-machine "
            "baseline/final comparison only.",
        ],
    }
    text = json.dumps(report, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n")
    print(text)

    # Bounded teardown: stop runners/timers, hide windows, do not invoke
    # MainWindow.closeEvent's full process-shutdown chain from a benchmark.
    try:
        from utils.task_runner import TaskRunner

        TaskRunner.stop_all_active()
    except Exception:
        pass
    for widget in app.topLevelWidgets():
        try:
            widget.hide()
        except Exception:
            pass
    app.processEvents()
    ok = bool(phases.get("mainwindow_cold_show", {}).get("ok"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
