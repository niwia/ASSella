#!/usr/bin/env python3
"""Real-subprocess tests for run_omega_json cancel-mode IO (omega_query).

A fake worker executable (temp python script) records stdin events with
timestamps; these tests pin the contract communicate() violated: with a
cancel_event, stdin stays OPEN for the call duration (the Rust --machine
token cancels itself on stdin EOF), a set event delivers the cancel line,
and timeouts kill + reap the child.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_query_run.py
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import run_omega_json  # noqa: E402

FAKE_SCRIPT = r'''
import os
import select
import sys
import time

mode = os.environ.get("FAKE_RUN_MODE", "complete")
events_path = os.environ.get("FAKE_RUN_EVENTS", "")
start = time.monotonic()


def record(label):
    if events_path:
        with open(events_path, "a") as fh:
            fh.write(f"{label} {time.monotonic() - start:.3f}\n")


if mode == "complete":
    # Watch stdin briefly for EOF/lines without blocking the exit path.
    fd = sys.stdin.buffer.fileno()
    deadline = start + 0.3
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.05)
        if ready:
            line = sys.stdin.buffer.readline()
            if not line:
                record("eof")
                break
            record(f"line:{line.decode('utf-8', 'replace').strip()}")
    record("done")
    print('{"ok": true}')
elif mode == "cancel":
    record("pid:%d" % os.getpid())
    for line in sys.stdin:
        record(f"line:{line.strip()}")
        if '"cancel"' in line:
            print("cancelled", file=sys.stderr)
            sys.exit(3)
    record("eof")
    sys.exit(0)
elif mode == "flood":
    # >64KiB pipe-buffer flood on BOTH streams: reader threads must drain
    # continuously or the child blocks on a full pipe (deadlock regression).
    sys.stderr.write("x" * 300000)
    sys.stderr.flush()
    sys.stdout.write("y" * 300000)
    sys.stdout.flush()
    print('{"ok": true}')
elif mode == "sleep":
    record("pid:%d" % os.getpid())
    time.sleep(30)
else:
    print(f"unknown mode {mode}", file=sys.stderr)
    sys.exit(9)
'''


class RunOmegaJsonCancelIoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="omega-run-fake-")
        cls.fake = os.path.join(cls._tmp.name, "omega_fake")
        with open(cls.fake, "w") as fh:
            fh.write(f"#!{sys.executable}\n" + FAKE_SCRIPT)
        os.chmod(cls.fake, 0o755)
        cls.events = os.path.join(cls._tmp.name, "events.txt")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _env(self, mode):
        try:
            os.unlink(self.events)
        except FileNotFoundError:
            pass
        return patch.dict(
            os.environ,
            {"FAKE_RUN_MODE": mode, "FAKE_RUN_EVENTS": self.events},
        )

    def _read_events(self):
        return Path(self.events).read_text().splitlines()

    def test_complete_does_not_close_stdin_early(self):
        with self._env("complete"):
            result = run_omega_json(
                ["verify"],
                cancel_event=threading.Event(),
                timeout=10,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"ok": True})
        events = self._read_events()
        eof_lines = [e for e in events if e.startswith("eof")]
        # EOF may only legitimately arrive once the child is finishing
        # (>= ~0.25s in); an immediate EOF is the old communicate() bug.
        for line in eof_lines:
            elapsed = float(line.rsplit(" ", 1)[1])
            self.assertGreaterEqual(elapsed, 0.25, events)
        self.assertTrue(any(e.startswith("done") for e in events), events)

    def test_cancel_event_delivers_cancel_line(self):
        event = threading.Event()
        outcome = {}

        def run_it():
            outcome["result"] = run_omega_json(
                ["verify"],
                cancel_event=event,
                timeout=10,
                binary=self.fake,
            )

        with self._env("cancel"):
            worker = threading.Thread(target=run_it, daemon=True)
            worker.start()
            time.sleep(0.3)
            event.set()
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive(), "run_omega_json did not return after cancel")
        result = outcome["result"]
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "cancelled")
        joined = "\n".join(self._read_events())
        self.assertIn('{"cmd":"cancel"}', joined)

    def test_flood_output_does_not_deadlock(self):
        # stdout carries 300KB of padding before the JSON line, so the
        # parse fails closed (invalid_json) — the regression being pinned
        # is completion without pipe deadlock, measured by wall time.
        t0 = time.monotonic()
        with self._env("flood"):
            res = run_omega_json(
                ["flood"], cancel_event=threading.Event(), timeout=15, binary=self.fake
            )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 10)
        self.assertFalse(res.ok)
        self.assertEqual(res.error_kind, "invalid_json")

    def test_timeout_kills_and_reaps_child(self):
        with self._env("sleep"):
            start = time.monotonic()
            result = run_omega_json(
                ["verify"],
                cancel_event=threading.Event(),
                timeout=1.0,
                binary=self.fake,
            )
            elapsed = time.monotonic() - start
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "timeout")
        self.assertLess(elapsed, 5.0)
        pid_line = next(
            e for e in self._read_events() if e.startswith("pid:")
        )
        pid = int(pid_line.split()[0].split(":")[1])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
