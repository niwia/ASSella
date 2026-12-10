#!/usr/bin/env python3
"""Test the no-client-library behaviour of the live PICS worker.

When ``steam[client]`` cannot be imported (missing package, or a missing
dependency such as ``eventemitter`` under an unsupported interpreter),
live Steam PICS is disabled and SteamCMD REST is the fallback. That
degraded mode must still be clean:

* the startup warning names the real import failure, not a generic
  "package not found";
* no worker thread is spawned (a thread whose run() exits immediately
  used to be recreated on every call and surface as
  "SteamClientWorker thread is dead");
* execute() fails fast with a clear unavailable error instead of
  waiting out the startup timeout.

The subprocess half blocks the ``eventemitter`` import so the failure
path is exercised identically whether or not this environment has a
working steam[client]. No network is touched.

    python3 scripts/test_pics_unavailable.py
"""
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)


def main() -> int:
    from core import steam_api

    print("=== inert worker when the client library is unavailable ===")
    saved_client = steam_api.SteamClient
    saved_instance = steam_api._steam_worker_instance
    try:
        steam_api.SteamClient = None
        steam_api._steam_worker_instance = None

        worker = steam_api.get_steam_worker()
        check(worker.is_alive() is False,
              "no worker thread is started without a client library")
        check(worker._started_evt.is_set() is False,
              "the inert worker never pretends to have started")
        check(steam_api.get_steam_worker() is worker,
              "the same inert instance is reused instead of respawning threads")

        started = time.time()
        error = None
        try:
            worker.execute("get_product_info", apps=[813230], timeout=30)
        except ConnectionError as e:
            error = e
        elapsed = time.time() - started
        check(error is not None and "unavailable" in str(error),
              "execute() raises a clear unavailable error")
        check(elapsed < 2.0,
              f"execute() fails fast instead of waiting out startup ({elapsed:.2f}s)")
    finally:
        steam_api.SteamClient = saved_client
        steam_api._steam_worker_instance = saved_instance

    print("=== the real import failure is surfaced at startup ===")
    probe = (
        "import sys, logging\n"
        "sys.modules['eventemitter'] = None\n"
        f"sys.path.insert(0, r'{SRC_DIR}')\n"
        "logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(name)s %(message)s')\n"
        "import core.steam_api as sa\n"
        "print('SteamClient=', sa.SteamClient)\n"
        "try:\n"
        "    sa.get_steam_worker().execute('get_product_info', apps=[813230], timeout=5)\n"
        "except ConnectionError as e:\n"
        "    print('EXECUTE_ERROR:', e)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
    )
    out = proc.stdout + proc.stderr
    check("SteamClient= None" in out, "blocked import leaves SteamClient unset")
    check("unavailable" in out, "startup warning reports the client as unavailable")
    check("eventemitter" in out or "No module named 'steam'" in out,
          "startup warning names the underlying import failure")
    check("package not found" not in out,
          "the generic 'package not found' message is gone")
    check("EXECUTE_ERROR:" in out and "unavailable" in out.split("EXECUTE_ERROR:", 1)[-1],
          "execute() in a fresh interpreter raises the unavailable error")
    check("thread is dead" not in out,
          "no 'thread is dead' errors from the inert worker")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL PICS UNAVAILABLE TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
