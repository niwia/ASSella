#!/usr/bin/env python3
"""Headless tests for core.omega_query (read-only omega_factor JSON wrapper).

A fake worker executable (temp-dir python script, env-driven via FAKE_MODE)
stands in for the real omega_factor binary; no network and no Qt are
involved. Modes: ok_json / malformed / nonzero / sleep / echo_args /
read_stdin_until_cancel.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_query.py
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import (  # noqa: E402
    omega_diff,
    omega_manifest,
    omega_pics,
    omega_plan,
    omega_verify,
    omega_workshop_info,
    run_omega_json,
)

FAKE_SCRIPT = r'''#!/usr/bin/env python3
import json
import os
import sys
import time

mode = os.environ.get("FAKE_MODE", "ok_json")
marker = os.environ.get("FAKE_MARKER")
if marker:
    with open(marker, "w") as fh:
        fh.write("spawned")
argv_file = os.environ.get("FAKE_ARGV_FILE")
if argv_file:
    with open(argv_file, "w") as fh:
        json.dump(sys.argv[1:], fh)

if mode == "ok_json":
    print(json.dumps({"apps": {}, "packages": {}}))
elif mode == "malformed":
    print("not json")
elif mode == "nonzero":
    print("boom", file=sys.stderr)
    sys.exit(3)
elif mode == "sleep":
    time.sleep(10)
elif mode == "echo_args":
    print(json.dumps({"argv": sys.argv[1:]}))
elif mode == "echo_stdin_args":
    print(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}))
elif mode == "verify_bad":
    print(json.dumps({"intact": False, "corrupt": ["x"]}))
elif mode == "verify_stream":
    for i in range(3):
        print(json.dumps({
            "event": "verify_progress",
            "files_checked": i,
            "files_total": 3,
            "bytes_checked": i * 10,
            "bytes_total": 30,
            "hashed_bytes": i * 10,
            "missing": 0,
            "corrupt": 0,
            "elapsed_ms": i * 100,
        }), flush=True)
        time.sleep(0.05)
    print(json.dumps({
        "event": "verify_result",
        "report": {"intact": True, "ok_files": 3},
    }), flush=True)
elif mode == "verify_stream_no_result":
    print(json.dumps({
        "event": "verify_progress", "files_checked": 1, "files_total": 1,
        "bytes_checked": 1, "bytes_total": 1, "hashed_bytes": 1,
        "missing": 0, "corrupt": 0, "elapsed_ms": 1,
    }), flush=True)
elif mode == "verify_stream_bad_line":
    print(json.dumps({
        "event": "verify_progress", "files_checked": 0, "files_total": 1,
        "bytes_checked": 0, "bytes_total": 1, "hashed_bytes": 0,
        "missing": 0, "corrupt": 0, "elapsed_ms": 0,
    }), flush=True)
    print("{not json", flush=True)
elif mode == "verify_stream_partial":
    print(json.dumps({"event": "verify_result", "report": {"intact": True}}), flush=True)
    sys.stdout.write('{"event": "verify_progress", "files_checked":')
    sys.stdout.flush()
elif mode == "read_stdin_until_cancel":
    for line in sys.stdin:
        try:
            cmd = json.loads(line).get("cmd")
        except Exception:
            cmd = None
        if cmd == "cancel":
            print("cancelled", file=sys.stderr)
            sys.exit(3)
    print("cancelled", file=sys.stderr)
    sys.exit(3)
else:
    print(f"unknown FAKE_MODE {mode}", file=sys.stderr)
    sys.exit(9)
'''


class OmegaQueryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="omega-query-fake-")
        cls.fake = os.path.join(cls._tmp.name, "omega_factor_fake")
        with open(cls.fake, "w") as fh:
            fh.write(FAKE_SCRIPT)
        os.chmod(cls.fake, 0o755)
        cls.argv_file = os.path.join(cls._tmp.name, "argv.json")
        cls.marker = os.path.join(cls._tmp.name, "marker.txt")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _env(self, mode):
        for path in (self.argv_file, self.marker):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        return mock.patch.dict(
            os.environ,
            {
                "FAKE_MODE": mode,
                "FAKE_ARGV_FILE": self.argv_file,
                "FAKE_MARKER": self.marker,
            },
        )

    def _recorded_argv(self):
        with open(self.argv_file) as fh:
            return json.load(fh)

    # 1. Happy path + argv shape.
    def test_pics_happy_and_argv(self):
        with self._env("ok_json"):
            result = omega_pics(
                [480, 730],
                proxy="socks5h://127.0.0.1:1080",
                cell_id=141,
                login_id=12345,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"apps": {}, "packages": {}})
        self.assertEqual(result.returncode, 0)
        self.assertIsNone(result.error_kind)

        with self._env("echo_args"):
            result = omega_pics(
                [480, 730],
                proxy="socks5h://127.0.0.1:1080",
                cell_id=141,
                login_id=12345,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["pics", "-app"])
        self.assertIn("480,730", argv)
        self.assertEqual(argv[argv.index("-proxy") + 1], "socks5h://127.0.0.1:1080")
        self.assertEqual(argv[argv.index("-cellid") + 1], "141")
        self.assertEqual(argv[argv.index("-loginid") + 1], "12345")
        self.assertNotIn("-no-depotfromapp", argv)

    def test_pics_no_depotfromapp_flag(self):
        with self._env("echo_args"):
            result = omega_pics(
                [480], follow_depotfromapp=False, binary=self.fake
            )
        self.assertTrue(result.ok, result.detail)
        self.assertIn("-no-depotfromapp", self._recorded_argv())

    # 1b. Package ids: -package replaces -app when only packages are given.
    def test_pics_packages_only_argv(self):
        with self._env("echo_args"):
            result = omega_pics([], packages=[1001, 1002], binary=self.fake)
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["pics", "-package"])
        self.assertIn("1001,1002", argv)
        self.assertNotIn("-app", argv)

    def test_pics_apps_and_packages_argv(self):
        with self._env("echo_args"):
            result = omega_pics(
                [480, 481],
                packages=[1001],
                follow_depotfromapp=False,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[argv.index("-app") + 1], "480,481")
        self.assertEqual(argv[argv.index("-package") + 1], "1001")
        self.assertIn("-no-depotfromapp", argv)

    # 1c. Access tokens travel via stdin only, never in argv.
    def test_pics_access_tokens_only_on_stdin(self):
        secret = 987654321
        with self._env("echo_stdin_args"):
            result = omega_pics(
                [480, 481],
                access_tokens={480: secret, "481": "42"},
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(
            result.data["stdin"], f'{{"apps": {{"480": {secret}, "481": 42}}}}'
        )
        argv = result.data["argv"]
        self.assertIn("--tokens-stdin", argv)
        joined = " ".join(argv)
        self.assertNotIn(str(secret), joined)
        self.assertNotIn("42", joined)

    def test_pics_unusable_access_tokens_skipped(self):
        # Tokens that are not non-negative integers are skipped, never sent.
        with self._env("echo_args"):
            result = omega_pics(
                [480, 481],
                access_tokens={480: "abc", 481: -5, 730: None},
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertNotIn("--tokens-stdin", self._recorded_argv())
        # A mix keeps only the usable entries.
        with self._env("echo_stdin_args"):
            result = omega_pics(
                [480, 481],
                access_tokens={480: "abc", 481: " 42 "},
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data["stdin"], '{"apps": {"481": 42}}')

    def test_pics_requires_app_or_package(self):
        with self.assertRaises(ValueError):
            omega_pics([], binary=self.fake)
        with self.assertRaises(ValueError):
            omega_pics([], packages=(), binary=self.fake)

    def test_run_omega_json_stdin_json_with_cancel_event_kills(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.3, cancel_event.set)
        with self._env("sleep"):
            timer.start()
            try:
                result = run_omega_json(
                    ["pics", "-app", "480", "--tokens-stdin"],
                    stdin_json={"apps": {}},
                    cancel_event=cancel_event,
                    binary=self.fake,
                )
            finally:
                timer.cancel()
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "cancelled")

    # 2. Missing binary.
    def test_binary_missing(self):
        result = omega_pics([480], binary="/nonexistent/omega")
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "binary_missing")
        self.assertIn("failed to launch", result.detail)
        # NOTE: binary="" falls back to find_omega_binary(); deliberately
        # not exercised here — on a dev host that could spawn the real
        # worker and touch the network.

    # 3. require_proxy refuses before spawn.
    def test_require_proxy_never_spawns(self):
        with self._env("ok_json"):
            result = omega_pics(
                [480], require_proxy=True, binary=self.fake
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "proxy_rejected")
        self.assertFalse(os.path.exists(self.marker))

    # 4. Bad scheme: rejected, secret never echoed.
    def test_https_proxy_rejected_without_leak(self):
        proxy = "https://user:pass@host:443"
        with self._env("ok_json"):
            result = omega_pics([480], proxy=proxy, binary=self.fake)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "proxy_rejected")
        self.assertNotIn("pass", result.detail)
        self.assertNotIn(proxy, result.detail)
        self.assertFalse(os.path.exists(self.marker))

    # 5. Nonzero exit.
    def test_nonzero_exit(self):
        with self._env("nonzero"):
            result = omega_pics([480], binary=self.fake)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "nonzero_exit")
        self.assertIn("boom", result.detail)
        self.assertEqual(result.returncode, 3)

    # 6. Malformed stdout.
    def test_malformed_json(self):
        with self._env("malformed"):
            result = omega_pics([480], binary=self.fake)
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "invalid_json")

    # 7. Timeout kills promptly.
    def test_timeout(self):
        with self._env("sleep"):
            start = time.monotonic()
            result = omega_pics([480], timeout=0.5, binary=self.fake)
            elapsed = time.monotonic() - start
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "timeout")
        self.assertLess(elapsed, 5.0)

    # 8. Cancel via machine-mode stdin watcher.
    def test_cancel_via_stdin(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.3, cancel_event.set)
        with self._env("read_stdin_until_cancel"):
            timer.start()
            try:
                result = omega_pics(
                    [480], cancel_event=cancel_event, binary=self.fake
                )
            finally:
                timer.cancel()
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "cancelled")
        self.assertIn("--machine", self._recorded_argv())

    # 9. workshop-info / manifest argv shapes.
    def test_workshop_info_argv(self):
        with self._env("echo_args"):
            result = omega_workshop_info([111, 222], binary=self.fake)
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["workshop-info", "-pubfile"])
        self.assertIn("111,222", argv)

    def test_manifest_argv_dir_variant(self):
        with self._env("echo_args"):
            result = omega_manifest(
                480,
                [(481, 111), (482, 222)],
                out_dir="/tmp/outdir",
                branch="public",
                use_lancache=True,
                cdn_servers=("http://a:80", "http://b:80"),
                depotkeys_file="/tmp/keys.txt",
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["manifest", "-app"])
        self.assertIn("480", argv)
        self.assertEqual(argv[argv.index("-depot") + 1], "481,482")
        self.assertEqual(argv[argv.index("-manifest") + 1], "111,222")
        self.assertEqual(argv[argv.index("-branch") + 1], "public")
        self.assertIn("-use-lancache", argv)
        self.assertEqual(
            [argv[i + 1] for i, a in enumerate(argv) if a == "-cdn-server"],
            ["http://a:80", "http://b:80"],
        )
        self.assertEqual(argv[argv.index("-dir") + 1], "/tmp/outdir")
        self.assertNotIn("-out", argv)
        self.assertEqual(argv[argv.index("-depotkeys") + 1], "/tmp/keys.txt")

    def test_manifest_argv_single_file_variant(self):
        with self._env("echo_args"):
            result = omega_manifest(
                480,
                [(481, 111)],
                single_file="/tmp/one.manifest",
                depotkey="ab" * 32,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[argv.index("-out") + 1], "/tmp/one.manifest")
        self.assertNotIn("-dir", argv)
        self.assertEqual(argv[argv.index("-depotkey") + 1], "ab" * 32)

    # 10. Programmer errors raise ValueError.
    def test_wrapper_value_errors(self):
        with self.assertRaises(ValueError):
            omega_pics([], binary=self.fake)
        with self.assertRaises(ValueError):
            omega_workshop_info([], binary=self.fake)
        with self.assertRaises(ValueError):
            omega_manifest(480, [], out_dir="/tmp/x", binary=self.fake)
        with self.assertRaises(ValueError):
            omega_manifest(
                480, [(481, 111)], out_dir="/tmp/x", single_file="/tmp/y",
                binary=self.fake,
            )
        with self.assertRaises(ValueError) as ctx:
            omega_manifest(480, [(481, 111)], binary=self.fake)
        self.assertIn("out_dir or single_file required", str(ctx.exception))

    # 11. diff/plan/verify wrappers (offline; no proxy/cell/login params).
    def test_diff_argv_and_value_errors(self):
        with self._env("echo_args"):
            result = omega_diff(
                "/tmp/old.manifest",
                "/tmp/new.manifest",
                depotkeys_file="/tmp/keys.txt",
                filelist="/tmp/list.txt",
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["diff", "-old"])
        self.assertEqual(argv[argv.index("-old") + 1], "/tmp/old.manifest")
        self.assertEqual(argv[argv.index("-new") + 1], "/tmp/new.manifest")
        self.assertEqual(argv[argv.index("-depotkeys") + 1], "/tmp/keys.txt")
        self.assertEqual(argv[argv.index("-filelist") + 1], "/tmp/list.txt")

        # Both key sources accepted (main.rs precedence: file wins per depot).
        with self._env("echo_args"):
            result = omega_diff(
                "/tmp/old.manifest",
                "/tmp/new.manifest",
                depotkeys_file="/tmp/keys.txt",
                depotkey="ab" * 32,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[argv.index("-depotkey") + 1], "ab" * 32)

        for bad in ("", None, "   "):
            with self.assertRaises(ValueError):
                omega_diff(bad, "/tmp/new.manifest", binary=self.fake)
            with self.assertRaises(ValueError):
                omega_diff("/tmp/old.manifest", bad, binary=self.fake)

    def test_diff_has_no_cancel_event_param(self):
        # cmd_diff ignores --machine (fast in-memory parse), so the wrapper
        # deliberately does not accept cancel_event.
        import inspect

        self.assertNotIn("cancel_event", inspect.signature(omega_diff).parameters)

    def test_plan_argv_validate_and_multi_depot(self):
        with self._env("echo_args"):
            result = omega_plan(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                app_id=480,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["plan", "-dir"])
        self.assertEqual(argv[argv.index("-dir") + 1], "/tmp/out")
        self.assertEqual(argv[argv.index("-depot") + 1], "481")
        self.assertEqual(
            argv[argv.index("-manifestfile") + 1], "/tmp/481_222.manifest"
        )
        self.assertEqual(argv[argv.index("-app") + 1], "480")
        self.assertNotIn("-validate", argv)

        with self._env("echo_args"):
            result = omega_plan(
                "/tmp/out",
                [481, 229006],
                manifest_files=["/tmp/a.manifest", "/tmp/b.manifest"],
                validate=True,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[argv.index("-depot") + 1], "481,229006")
        self.assertEqual(
            [argv[i + 1] for i, a in enumerate(argv) if a == "-manifestfile"],
            ["/tmp/a.manifest", "/tmp/b.manifest"],
        )
        self.assertIn("-validate", argv)

        # Single shared manifest_files entry (directory semantics in main.rs).
        with self._env("echo_args"):
            result = omega_plan(
                "/tmp/out",
                [481, 229006],
                manifest_files=["/tmp/mandir"],
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)

    def test_plan_verify_value_errors(self):
        with self.assertRaises(ValueError):
            omega_plan("/tmp/out", [], manifest_files=["/tmp/a"], binary=self.fake)
        with self.assertRaises(ValueError):
            omega_plan("/tmp/out", [481], manifest_files=[], binary=self.fake)
        with self.assertRaises(ValueError):
            omega_plan(
                "/tmp/out",
                [481, 482],
                manifest_files=["/tmp/a", "/tmp/b", "/tmp/c"],
                binary=self.fake,
            )
        with self.assertRaises(ValueError):
            omega_verify(
                "",
                [481],
                manifest_files=["/tmp/a"],
                binary=self.fake,
            )

    def test_verify_argv_and_intact_false_payload(self):
        with self._env("verify_bad"):
            result = omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"intact": False, "corrupt": ["x"]})

        with self._env("echo_args"):
            result = omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        argv = self._recorded_argv()
        self.assertEqual(argv[:2], ["verify", "-dir"])
        self.assertNotIn("-validate", argv)

    def test_verify_cancel_forwarding(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.3, cancel_event.set)
        with self._env("read_stdin_until_cancel"):
            timer.start()
            try:
                result = omega_verify(
                    "/tmp/out",
                    [481],
                    manifest_files=["/tmp/481_222.manifest"],
                    cancel_event=cancel_event,
                    binary=self.fake,
                )
            finally:
                timer.cancel()
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "cancelled")
        self.assertIn("--machine", self._recorded_argv())

    def test_verify_streaming_progress_and_result(self):
        seen = []
        with self._env("verify_stream"):
            result = omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                on_progress=seen.append,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"intact": True, "ok_files": 3})
        self.assertEqual([e["files_checked"] for e in seen], [0, 1, 2])
        self.assertTrue(all(e["event"] == "verify_progress" for e in seen))
        self.assertIn("--progress", self._recorded_argv())

    def test_verify_streaming_callback_exception_does_not_fail(self):
        calls = []

        def boom(event):
            calls.append(event)
            raise RuntimeError("ui exploded")

        with self._env("verify_stream"):
            result = omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                on_progress=boom,
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"intact": True, "ok_files": 3})
        self.assertEqual(len(calls), 3)

    def test_verify_streaming_protocol_errors_are_invalid_json(self):
        for mode in (
            "verify_stream_no_result",
            "verify_stream_bad_line",
            "verify_stream_partial",
        ):
            with self._env(mode):
                result = omega_verify(
                    "/tmp/out",
                    [481],
                    manifest_files=["/tmp/481_222.manifest"],
                    on_progress=lambda event: None,
                    binary=self.fake,
                )
            self.assertFalse(result.ok, mode)
            self.assertEqual(result.error_kind, "invalid_json", mode)

    def test_verify_streaming_cancel_forwards_and_terminates(self):
        cancel_event = threading.Event()
        timer = threading.Timer(0.3, cancel_event.set)
        with self._env("read_stdin_until_cancel"):
            timer.start()
            try:
                result = omega_verify(
                    "/tmp/out",
                    [481],
                    manifest_files=["/tmp/481_222.manifest"],
                    cancel_event=cancel_event,
                    on_progress=lambda event: None,
                    binary=self.fake,
                )
            finally:
                timer.cancel()
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "cancelled")
        argv = self._recorded_argv()
        self.assertIn("--machine", argv)
        self.assertIn("--progress", argv)

    def test_verify_without_progress_keeps_plain_json(self):
        with self._env("verify_bad"):
            result = omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                binary=self.fake,
            )
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.data, {"intact": False, "corrupt": ["x"]})
        with self._env("echo_args"):
            omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/481_222.manifest"],
                binary=self.fake,
            )
        self.assertNotIn("--progress", self._recorded_argv())

    def test_plan_verify_timeout_defaults_and_override(self):
        import inspect

        self.assertEqual(
            inspect.signature(omega_plan).parameters["timeout"].default, 600.0
        )
        self.assertEqual(
            inspect.signature(omega_verify).parameters["timeout"].default, 600.0
        )
        with self._env("sleep"):
            start = time.monotonic()
            result = omega_plan(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/a.manifest"],
                timeout=0.5,
                binary=self.fake,
            )
            elapsed = time.monotonic() - start
        self.assertFalse(result.ok)
        self.assertEqual(result.error_kind, "timeout")
        self.assertLess(elapsed, 5.0)

    def test_inspect_wrappers_offline_discipline(self):
        calls = [
            lambda: omega_diff("/tmp/o", "/tmp/n", binary=self.fake),
            lambda: omega_plan(
                "/tmp/out", [481], manifest_files=["/tmp/a"], binary=self.fake
            ),
            lambda: omega_verify(
                "/tmp/out", [481], manifest_files=["/tmp/a"], binary=self.fake
            ),
        ]
        for call in calls:
            with self._env("echo_args"):
                result = call()
            self.assertTrue(result.ok, result.detail)
            argv = self._recorded_argv()
            for flag in ("-proxy", "-cellid", "-loginid"):
                self.assertNotIn(flag, argv)
        with self.assertRaises(TypeError):
            omega_plan(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/a"],
                proxy="socks5h://127.0.0.1:1080",
                binary=self.fake,
            )
        with self.assertRaises(TypeError):
            omega_diff("/tmp/o", "/tmp/n", proxy="socks5h://127.0.0.1:1080", binary=self.fake)
        with self.assertRaises(TypeError):
            omega_verify(
                "/tmp/out",
                [481],
                manifest_files=["/tmp/a"],
                require_proxy=True,
                binary=self.fake,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
