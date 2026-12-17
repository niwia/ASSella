#!/usr/bin/env python3
"""Tests for the read-only verify audit (VerifyAuditResult + session pre-check).

run_readonly_verify_audit is exercised with a fake omega_verify (manifest and
depotkeys files are real temp files); VerifySession is driven with a
synchronous fake host and fake auditor, mirroring test_verify_session.py.
No network, no Qt beyond offscreen import safety.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_omega_verify_audit.py
"""

import json
import os
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(
    0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
)

from core.omega_query import OmegaQueryResult  # noqa: E402
from core.verify_flow import (  # noqa: E402
    ERROR,
    LOCAL,
    PINNED,
    VerifyAuditResult,
    VerifyOutcome,
    VerifySession,
    read_snapshot_zip_gids,
    resolve_pinned_verify_outcome,
    run_readonly_verify_audit,
    verify_pinned_install_identity,
)
from ui.dialogs.library import actions as library_actions  # noqa: E402

BUNDLE_KEY = "aa" * 32
DKM_KEY_481 = "bb" * 32
DKM_KEY_229006 = "cc" * 32


def _write_bundle(path: Path, members: dict) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return str(path)


def _fake_dkm(keys):
    cls = MagicMock()
    cls.return_value.get_depot_keys.return_value = keys
    return patch("managers.depot_key_manager.DepotKeyManager", cls)


class RunReadonlyAuditTests(unittest.TestCase):
    def _fixture(self, tmp: Path):
        install = tmp / "install"
        (install / ".DepotDownloader").mkdir(parents=True)
        (install / ".DepotDownloader" / "229006_555.manifest").write_bytes(
            b"FALLBACK229006"
        )
        bundle = tmp / "bundle.zip"
        _write_bundle(
            bundle,
            {
                "481_222.manifest": b"MANIFEST481",
                "480.lua": f'addappid(481, 1, "{BUNDLE_KEY}")\n'.encode(),
            },
        )
        return str(install), str(bundle)

    def test_intact_parse_and_keys_merge(self):
        captured = {}

        def fake_omega(out_dir, depots, *, manifest_files, depotkeys_file=None, **kw):
            captured["out_dir"] = out_dir
            captured["depots"] = list(depots)
            captured["manifest_bytes"] = [
                Path(p).read_bytes() for p in manifest_files
            ]
            captured["cancel_event"] = kw.get("cancel_event")
            captured["timeout"] = kw.get("timeout")
            if depotkeys_file is not None:
                captured["keys_text"] = Path(depotkeys_file).read_text()
                captured["keys_mode"] = stat.S_IMODE(
                    os.stat(depotkeys_file).st_mode
                )
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": True,
                    "total_files": 9,
                    "ok_files": 9,
                    "verified_bytes": 123456,
                    "missing": [],
                    "size_mismatch": [],
                    "corrupt": [],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._fixture(Path(tmp))
            event = threading.Event()
            with _fake_dkm({"481": DKM_KEY_481, "229006": DKM_KEY_229006}), patch(
                "core.omega_query.omega_verify", fake_omega
            ):
                result = run_readonly_verify_audit(
                    "480",
                    install,
                    bundle,
                    {"481": "222", "229006": "555"},
                    cancel_event=event,
                )

        self.assertIsNotNone(result)
        self.assertTrue(result.intact)
        self.assertEqual(result.total_files, 9)
        self.assertEqual(result.ok_files, 9)
        self.assertEqual(result.verified_bytes, 123456)
        self.assertEqual(result.missing, ())
        # Zip member extracted for 481; .DepotDownloader fallback for 229006.
        self.assertEqual(
            captured["manifest_bytes"], [b"MANIFEST481", b"FALLBACK229006"]
        )
        self.assertEqual(captured["depots"], ["481", "229006"])
        self.assertIs(captured["cancel_event"], event)
        self.assertEqual(captured["timeout"], 600)
        # Keys merged: DKM overrides bundle lua for 481, adds 229006.
        self.assertEqual(
            captured["keys_text"],
            f"481;{DKM_KEY_481}\n229006;{DKM_KEY_229006}\n",
        )
        self.assertEqual(captured["keys_mode"], 0o600)

    def test_findings_parse_and_dedup_properties(self):
        def fake_omega(*_a, **_kw):
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": False,
                    "total_files": 9,
                    "ok_files": 4,
                    "verified_bytes": 999,
                    "missing": ["a.txt"],
                    "size_mismatch": ["b.txt"],
                    "corrupt": ["b.txt", "c.txt"],
                    "symlink_mismatch": ["d.txt"],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._fixture(Path(tmp))
            with _fake_dkm({}), patch("core.omega_query.omega_verify", fake_omega):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"481": "222"}
                )
        self.assertIsNotNone(result)
        self.assertFalse(result.intact)
        self.assertEqual(result.modified_or_corrupt, ("b.txt", "c.txt", "d.txt"))
        self.assertEqual(result.all_affected, ("a.txt", "b.txt", "c.txt", "d.txt"))

    def test_binary_missing_returns_none(self):
        miss = OmegaQueryResult(
            ok=False, error_kind="binary_missing", detail="not found"
        )
        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._fixture(Path(tmp))
            with _fake_dkm({}), patch(
                "core.omega_query.omega_verify", return_value=miss
            ):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"481": "222"}
                )
        self.assertIsNone(result)

    def test_missing_manifest_everywhere_returns_none_without_calling(self):
        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._fixture(Path(tmp))
            with _fake_dkm({}), patch(
                "core.omega_query.omega_verify"
            ) as mock_omega:
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"999": "1"}
                )
        self.assertIsNone(result)
        mock_omega.assert_not_called()

    def test_on_progress_forwarded_to_omega_verify(self):
        captured = {}

        def fake_omega(*_a, **kw):
            captured["on_progress"] = kw.get("on_progress")
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": True,
                    "total_files": 1,
                    "ok_files": 1,
                    "verified_bytes": 1,
                    "missing": [],
                    "size_mismatch": [],
                    "corrupt": [],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        def cb(_event):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._fixture(Path(tmp))
            with _fake_dkm({}), patch("core.omega_query.omega_verify", fake_omega):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"481": "222"}, on_progress=cb
                )
        self.assertIsNotNone(result)
        self.assertIs(captured["on_progress"], cb)

    def test_missing_zip_path_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "install"
            install.mkdir()
            result = run_readonly_verify_audit(
                "480", str(install), str(Path(tmp) / "nope.zip"), {"481": "222"}
            )
        self.assertIsNone(result)


class FakeHost:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.asked = []
        self.submitted = []
        self.downloads = []
        self.cancelled = 0
        self.warnings = []
        self.async_calls = 0

    def ask(self, prompt):
        self.asked.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt: {prompt.kind}")
        return self.answers.pop(0)

    def submit_local(self, local_zip, game_data):
        self.submitted.append((local_zip, game_data))

    def download_full(self, game_data):
        self.downloads.append(game_data)

    def cancel(self):
        self.cancelled += 1

    def warn(self, title, message):
        self.warnings.append((title, message))

    def run_async(self, work, done):
        self.async_calls += 1
        done(work())


class FakeResolver:
    def __init__(self, outcome):
        self.outcome = outcome

    def __call__(self, app_id, branch, local_zip, install_path=None):
        return self.outcome


def _local_outcome(local_zip="bundle.zip"):
    return VerifyOutcome(
        LOCAL,
        local_zip=local_zip,
        live_gids={"481": "222"},
        target_gids={"481": "222"},
    )


class VerifySessionAuditTests(unittest.TestCase):
    def _session(self, host, auditor, game_data=None):
        gd = game_data if game_data is not None else {
            "appid": "480",
            "install_path": "/tmp/install",
            "branch": "public",
        }
        session = VerifySession(
            "480",
            "public",
            "Test Game",
            gd,
            "bundle.zip",
            host=host,
            resolver=FakeResolver(_local_outcome()),
            auditor=auditor,
        )
        return session, gd

    def test_no_auditor_submits_immediately(self):
        host = FakeHost()
        session, _gd = self._session(host, auditor=None)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(host.asked, [])
        self.assertEqual(host.async_calls, 1)  # resolver only

    def _findings_audit(self):
        return VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=2,
            verified_bytes=0,
            missing=("gone.txt",),
            corrupt=("bad.bin",),
            missing_by_depot={"101": ("gone.txt",), "102": ()},
            corrupt_by_depot={"101": (), "102": ("bad.bin",)},
            file_sizes={"gone.txt": 111, "bad.bin": 222},
        )

    def _findings_host(self, findings_result):
        host = FakeHost()
        host.findings_prompts = []

        def ask_findings(prompt):
            host.findings_prompts.append(prompt)
            return findings_result

        host.ask_findings = ask_findings
        return host

    def test_findings_subset_checked_stamps_subset_only(self):
        host = self._findings_host(("repair", frozenset({"gone.txt"})))
        audit = self._findings_audit()
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(gd["selected_files_list"], ["gone.txt"])
        self.assertEqual(
            gd["selected_files_by_depot"], {"101": ["gone.txt"], "102": []}
        )
        items = host.findings_prompts[0].items
        self.assertEqual(
            items,
            (
                ("gone.txt", 111, "missing", "101"),
                ("bad.bin", 222, "modified", "102"),
            ),
        )

    def test_findings_empty_checked_cancels_without_stamps(self):
        host = self._findings_host(("repair", frozenset()))
        audit = self._findings_audit()
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertNotIn("selected_files_list", gd)
        self.assertNotIn("selected_files_by_depot", gd)

    def test_findings_full_pops_stamps_and_submits(self):
        host = self._findings_host(("full", frozenset()))
        audit = self._findings_audit()
        gd = {
            "appid": "480",
            "install_path": "/tmp/install",
            "branch": "public",
            "selected_files_list": ["stale.txt"],
            "selected_files_by_depot": {"101": ["stale.txt"]},
        }
        session, gd = self._session(host, auditor=lambda *a, **k: audit, game_data=gd)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertNotIn("selected_files_list", gd)
        self.assertNotIn("selected_files_by_depot", gd)

    def test_findings_cancel_no_submit(self):
        host = self._findings_host(("cancel", frozenset({"gone.txt"})))
        audit = self._findings_audit()
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertNotIn("selected_files_list", gd)

    def test_findings_plain_string_repair_all_tolerated(self):
        host = self._findings_host("repair_all")
        audit = self._findings_audit()
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(gd["selected_files_list"], ["gone.txt", "bad.bin"])

    def test_public_cancel_sets_audit_event_and_stops_promptly(self):
        host = FakeHost()
        started = threading.Event()

        def blocking_auditor(app_id, install_path, local_zip, target_gids, cancel_event=None):
            started.set()
            cancel_event.wait(timeout=10)
            return None

        session, _gd = self._session(host, auditor=blocking_auditor)
        thread = threading.Thread(target=session.start, daemon=True)
        thread.start()
        self.assertTrue(started.wait(timeout=5), "auditor never started")
        session.cancel()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "session did not stop after cancel()")
        self.assertTrue(session._audit_cancel_event.is_set())
        self.assertEqual(host.cancelled, 1)
        self.assertEqual(host.submitted, [])

    def test_audit_none_falls_through_to_submit(self):
        host = FakeHost()
        seen = {}

        def auditor(app_id, install_path, local_zip, target_gids, cancel_event=None):
            seen["args"] = (app_id, install_path, local_zip, dict(target_gids))
            seen["event"] = cancel_event
            return None

        session, _gd = self._session(host, auditor=auditor)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(host.asked, [])
        self.assertEqual(seen["args"][3], {"481": "222"})
        self.assertIsInstance(seen["event"], threading.Event)

    def test_intact_done_finishes_without_submit(self):
        host = FakeHost(answers=["done"])
        audit = VerifyAuditResult(
            intact=True, total_files=3, ok_files=3, verified_bytes=2048
        )
        session, _gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(host.cancelled, 1)
        self.assertTrue(session._finished)
        self.assertEqual(host.asked[0].kind, "audit_intact")
        self.assertIn("3 of 3", host.asked[0].message)
        self.assertEqual(
            [v for _label, v in host.asked[0].choices], ["done", "full"]
        )

    def test_intact_full_clears_stale_filelist_and_submits(self):
        host = FakeHost(answers=["full"])
        audit = VerifyAuditResult(
            intact=True, total_files=1, ok_files=1, verified_bytes=10
        )
        gd = {
            "appid": "480",
            "install_path": "/tmp/install",
            "selected_files_list": ["stale.txt"],
        }
        session, gd = self._session(host, auditor=lambda *a, **k: audit, game_data=gd)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertNotIn("selected_files_list", gd)

    def test_mixed_findings_repair_missing_only(self):
        host = FakeHost(answers=["repair_missing"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=2,
            verified_bytes=100,
            missing=("gone.txt",),
            size_mismatch=("size.bin",),
            corrupt=("bad.bin",),
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(gd["selected_files_list"], ["gone.txt"])
        values = [v for _label, v in host.asked[0].choices]
        self.assertEqual(values, ["repair_missing", "repair_all", "cancel"])
        self.assertEqual(host.asked[0].kind, "audit_findings")

    def test_mixed_findings_repair_all_uses_all_affected(self):
        host = FakeHost(answers=["repair_all"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=1,
            verified_bytes=0,
            missing=("gone.txt",),
            corrupt=("bad.bin", "gone.txt"),
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(gd["selected_files_list"], ["gone.txt", "bad.bin"])

    def test_corrupt_only_choices_and_cancel(self):
        host = FakeHost(answers=["cancel"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=2,
            ok_files=1,
            verified_bytes=0,
            corrupt=("bad.bin",),
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(host.cancelled, 1)
        self.assertNotIn("selected_files_list", gd)
        values = [v for _label, v in host.asked[0].choices]
        self.assertEqual(values, ["repair_all", "full", "cancel"])


class StartVerifySessionAuditorTests(unittest.TestCase):
    def test_start_verify_session_passes_auditor(self):
        captured = {}

        class FakeSession:
            def __init__(self, *args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs

            def start(self):
                captured["started"] = True

        fake_self = object.__new__(library_actions.LibraryActionsMixin)
        game_data = {"appid": "480", "install_path": "/tmp/install"}
        with patch.object(
            library_actions,
            "_resolve_verify_install_dir",
            return_value="/tmp/install",
        ), patch("core.verify_flow.VerifySession", FakeSession), patch(
            "core.verify_flow.run_readonly_verify_audit", return_value=None
        ) as audit:
            fake_self._start_verify_session(
                "480", "public", "Test Game", game_data, None, "bundle.zip"
            )
        self.assertTrue(captured.get("started"))
        # The injected auditor is the progress-forwarding wrapper around the
        # real audit, not the bare function.
        self.assertTrue(callable(captured["kwargs"]["auditor"]))
        result = captured["kwargs"]["auditor"](
            "480", "/tmp/install", "bundle.zip", {"481": "222"}, cancel_event=None
        )
        self.assertIsNone(result)
        audit.assert_called_once()
        args, kwargs = audit.call_args
        self.assertEqual(args, ("480", "/tmp/install", "bundle.zip", {"481": "222"}))
        self.assertIsNone(kwargs["cancel_event"])
        self.assertTrue(callable(kwargs["on_progress"]))


def _make_manifest_bytes(depot_id: int, manifest_id: int) -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)

    mapping = (
        _varint((1 << 3) | 2)
        + _varint(len(b"bin/game.exe"))
        + b"bin/game.exe"
        + _varint((2 << 3) | 0)
        + b"\x00"
    )
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = (
        _varint((1 << 3) | 0)
        + _varint(int(depot_id))
        + _varint((2 << 3) | 0)
        + _varint(int(manifest_id))
    )
    return (
        b"\xd0\x17\xf6\x71"
        + len(payload).to_bytes(4, "little")
        + payload
        + b"\xbe\x12\x48\x1f"
        + len(meta).to_bytes(4, "little")
        + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class VersionAwareVerifyTests(unittest.TestCase):
    def _run(self, root, answers, *, offline=False, no_old=False):
        from utils.assella_metadata import write_accela_metadata
        from core.tasks.depot_reconcile import reconcile_saved_depots

        game = root / "steamapps/common/game"
        state = game / ".DepotDownloader"
        gd = {"appid": "480", "installdir": "game", "install_path": str(game), "buildid": "100",
              "selected_depots_list": ["481"], "manifests": {"481": "222"},
              "selected_files_list": ["old-filter"], "_verify_local_only": offline}
        self.assertTrue(write_accela_metadata(str(root), gd, 0))
        if not no_old:
            (state / "481_222.manifest").write_bytes(_make_manifest_bytes(481, 222))
        (state / "481_333.manifest").write_bytes(_make_manifest_bytes(481, 333))
        self.assertEqual(reconcile_saved_depots({"481": "333"}, str(game))[0], {"481": "222"})
        live = _write_bundle(root / "live.zip", {"481_333.manifest": _make_manifest_bytes(481, 333)})
        host = FakeHost(answers)
        auditor = MagicMock(return_value=VerifyAuditResult(intact=True, ok_files=1, total_files=1, verified_bytes=0))
        with (_fake_dkm({"481": DKM_KEY_481}),
              patch("core.verify_flow.get_live_depots", return_value=({"481": {"manifests": {"public": {"gid": "333"}}}}, {})) as lookup,
              patch("core.verify_flow.refresh_via_provider") as refresh):
            VerifySession("480", "public", "Game", gd, live, host, auditor=auditor).start()
            refresh.assert_not_called()
            if offline:
                lookup.assert_not_called()
        self.assertEqual(read_snapshot_zip_gids(live), {"481": "333"})
        return host, auditor

    def test_installed_audit_uses_old_gid_even_with_newer_cached_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            host, audit = self._run(Path(tmp), ["installed", "done"])
            self.assertEqual([p.kind for p in host.asked], ["version_choice", "audit_intact"])
            self.assertEqual(audit.call_args.args[3], {"481": "222"})
            self.assertEqual(read_snapshot_zip_gids(audit.call_args.args[2]), {"481": "222"})
            self.assertFalse(host.submitted)

    def test_update_is_full_and_never_shows_corruption_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            host, audit = self._run(Path(tmp), ["update"])
            audit.assert_not_called()
            self.assertEqual(len(host.submitted), 1, host.warnings)
            job = host.submitted[0][1]
            self.assertNotIn("selected_files_list", job)
            self.assertEqual(job["_verify_target_gids"], {"481": "333"})

    def test_offline_installed_audit_never_substitutes_a_newer_manifest(self):
        for missing in (True, False):
            with tempfile.TemporaryDirectory() as tmp:
                host, audit = self._run(Path(tmp), ["done"], offline=True, no_old=missing)
                self.assertEqual(audit.call_count, int(not missing))
                self.assertEqual(bool(host.warnings), missing)
                self.assertFalse(host.submitted)

    def test_legacy_ddm_record_disambiguates_history_and_pin(self):
        import zlib
        from core.verify_flow import read_installed_gids, _installed_outcome, INSTALLED

        with tempfile.TemporaryDirectory() as tmp, _no_recorded_build():
            _, game = _pinned_layout(Path(tmp))
            state = game / '.DepotDownloader'
            state.mkdir()
            for gid in (222, 333):
                (state / f'481_{gid}.manifest').write_bytes(_make_manifest_bytes(481, gid))
            # protobuf-net map entries 481:222 and 482:333, raw DEFLATE
            raw = bytes.fromhex('0a0608e10310de010a0608e20310cd02')
            config = state / 'depot.config'
            compressor = zlib.compressobj(wbits=-15)
            config.write_bytes(compressor.compress(raw) + compressor.flush())
            self.assertEqual(read_installed_gids('480', game), {'481': '222', '482': '333'})
            (state / 'metadata.json').write_text(json.dumps(dict(appid='480', selected_depots_list=['481'])))
            self.assertEqual(_installed_outcome('480', game, Path(tmp) / 'live.zip').kind, INSTALLED)
            for gid, expected in [('222', True), ('333', False)]:
                self.assertEqual(verify_pinned_install_identity('480', game, PINNED_BID, {'481': gid})[0], expected)
            config.write_bytes(config.read_bytes()[:-1])
            self.assertFalse(read_installed_gids('480', game))
            self.assertFalse(verify_pinned_install_identity('480', game, PINNED_BID, {'481': '222'})[0])

    def test_damaged_metadata_needs_committed_state_for_installed_snapshot(self):
        from core.verify_flow import _installed_outcome, ERROR, INSTALLED

        with tempfile.TemporaryDirectory() as tmp:
            _, game = _pinned_layout(Path(tmp))
            state = game / '.DepotDownloader'
            state.mkdir()
            (state / 'metadata.json').write_bytes(b'{')
            (state / '481_222.manifest').write_bytes(_make_manifest_bytes(481, 222))
            live = Path(tmp) / 'live.zip'
            self.assertEqual(_installed_outcome('480', game, live).kind, ERROR)
            (state / 'depot.json').write_text(json.dumps({'depots': {'481': {'manifest_id': 222}}}))
            self.assertEqual(_installed_outcome('480', game, live).kind, INSTALLED)

    def test_snapshot_cleanup_respects_installed_games_and_other_apps(self):
        from utils import game_cache

        with tempfile.TemporaryDirectory() as tmp, patch.object(game_cache, '_base', return_value=Path(tmp)), \
                patch.object(game_cache, '_data', side_effect=lambda name: Path(tmp) / name), \
                patch('utils.helpers.get_cache_dir', return_value=tmp), patch.object(game_cache, '_protected_appids') as protected:
            snapshots = Path(tmp) / 'hubcap_manifests/installed'
            archive = snapshots / ('a' * 64) / 'accela_fetch_480.zip'
            archive.parent.mkdir(parents=True)
            archive.touch()
            other = snapshots / ('b' * 64) / 'accela_fetch_481.zip'
            other.parent.mkdir()
            other.touch()
            protected.return_value = {'480'}
            game_cache.clear_game_cache('480')
            self.assertTrue(archive.exists())
            protected.return_value = set()
            self.assertIn('480', game_cache._cached_appids())
            game_cache.clear_game_cache('480')
            self.assertFalse(archive.parent.exists())
            self.assertTrue(other.exists())

    def test_queued_subset_cannot_upgrade_either_backend(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        for omega in (False, True):
            task = DownloadDepotsTask()
            gd = {"appid": "480", "job_type": "verify", "_verify_target_gids": {"481": "333"},
                  "depots": {"481": {"key": DKM_KEY_481}}, "selected_files_list": ["one"]}
            try:
                with tempfile.TemporaryDirectory() as tmp, patch("core.verify_flow.read_installed_gids", return_value={"481": "222"}):
                    with self.assertRaisesRegex(RuntimeError, "cannot change builds"):
                        task._prepare_downloads(gd, ["481"], tmp, for_omega=omega, require_dotnet=False)
            finally:
                task._cleanup_temp_files()


class SelectedFilesForwardingTests(unittest.TestCase):
    """selected_files_list stamped by the audit must reach PreparedDepot.

    Seam pinned: DownloadDepotsTask._prepare_downloads (the first hop that
    materializes game_data into structured records) — it must turn
    game_data["selected_files_list"] into PreparedDepot.filelist_path with
    normalized lines, and render -validate/-filelist into the DDM argv.
    The upstream hops (session stamp -> metadata dict copy -> job queue
    JSON round-trip -> task-manager merge) carry the key verbatim by
    construction (traced in the commit report).
    """

    def test_prepare_downloads_builds_filelist_from_game_data(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = DownloadDepotsTask()
        valid_mf = _make_manifest_bytes(481, 222)
        mf_dir = Path(tempfile.gettempdir()) / "mistwalker_manifests"
        mf_dir.mkdir(parents=True, exist_ok=True)
        mf_path = mf_dir / "481_222.manifest"
        mf_path.write_bytes(valid_mf)
        game_data = {
            "appid": "480",
            "branch": "public",
            "job_type": "verify",
            "manifests": {"481": "222"},
            "depots": {"481": {"size": "1000", "key": "ab" * 32}},
            "selected_files_list": ["bin\\game.exe", "data/file.txt"],
        }
        try:
            with patch(
                "core.tasks.download_depots_task.get_dotnet_path",
                return_value="dotnet",
            ), patch(
                "core.morrenus_api.generate_single_manifest",
                return_value=(valid_mf, None),
            ):
                prepared = task._prepare_downloads(game_data, ["481"], "/tmp")
            depot = prepared.depots[0]
            self.assertTrue(depot.validate)
            self.assertIsNotNone(depot.filelist_path)
            lines = Path(depot.filelist_path).read_text().splitlines()
            self.assertEqual(lines, ["bin/game.exe", "data/file.txt"])
            argv = depot.to_ddm_argv("dotnet", "DepotDownloader.dll", "480")
            self.assertIn("-validate", argv)
            self.assertEqual(argv[argv.index("-filelist") + 1], depot.filelist_path)
        finally:
            task._cleanup_temp_files()
            mf_path.unlink(missing_ok=True)


class PerDepotPrepTests(unittest.TestCase):
    def test_prepare_skips_intact_sibling_and_uses_per_depot_filelist(self):
        from core.tasks.download_depots_task import DownloadDepotsTask

        task = DownloadDepotsTask()
        mf_dir = Path(tempfile.gettempdir()) / "mistwalker_manifests"
        mf_dir.mkdir(parents=True, exist_ok=True)
        mf481 = mf_dir / "481_222.manifest"
        mf229006 = mf_dir / "229006_555.manifest"
        mf481.write_bytes(_make_manifest_bytes(481, 222))
        mf229006.write_bytes(_make_manifest_bytes(229006, 555))
        game_data = {
            "appid": "480",
            "branch": "public",
            "job_type": "verify",
            "manifests": {"481": "222", "229006": "555"},
            "depots": {
                "481": {"size": "1000", "key": "ab" * 32},
                "229006": {"size": "1000", "key": "cd" * 32},
            },
            "_verify_target_gids": {"481": "222", "229006": "555"},
            # Flat list must be ignored while the by-depot mapping is active.
            "selected_files_list": ["union.dll"],
            "selected_files_by_depot": {"481": ["a.dll"], "229006": []},
        }
        try:
            with patch(
                "core.tasks.download_depots_task.get_dotnet_path",
                return_value="dotnet",
            ), patch(
                "core.morrenus_api.generate_single_manifest",
                side_effect=lambda d, g, **kw: (
                    _make_manifest_bytes(int(d), int(g)),
                    None,
                ),
            ), patch("core.verify_flow.read_installed_gids", return_value=game_data["manifests"]):
                prepared = task._prepare_downloads(
                    game_data, ["481", "229006"], "/tmp"
                )
            self.assertEqual([d.depot_id for d in prepared.depots], ["481"])
            depot = prepared.depots[0]
            self.assertIsNotNone(depot.filelist_path)
            lines = Path(depot.filelist_path).read_text().splitlines()
            self.assertEqual(lines, ["a.dll"])
            commands = prepared.commands
            self.assertEqual(len(commands), 1)
            self.assertIn("-filelist", commands[0])
            self.assertEqual(
                commands[0][commands[0].index("-filelist") + 1],
                depot.filelist_path,
            )
            self.assertIn("-validate", commands[0])
        finally:
            task._cleanup_temp_files()
            mf481.unlink(missing_ok=True)
            mf229006.unlink(missing_ok=True)


class AuditResultDedupTests(unittest.TestCase):
    def test_dedup_preserves_order(self):
        result = VerifyAuditResult(
            intact=False,
            total_files=0,
            ok_files=0,
            verified_bytes=0,
            missing=("b.txt", "a.txt"),
            size_mismatch=("c.txt", "a.txt"),
            corrupt=("c.txt", "d.txt"),
            symlink_mismatch=("b.txt", "e.txt"),
        )
        self.assertEqual(
            result.modified_or_corrupt,
            ("c.txt", "a.txt", "d.txt", "b.txt", "e.txt"),
        )
        self.assertEqual(
            result.all_affected,
            ("b.txt", "a.txt", "c.txt", "d.txt", "e.txt"),
        )


def _real_manifest(files):
    """Serialized steam DepotManifest from (name, size, sha) triples."""
    from steam.core.manifest import DepotManifest

    man = DepotManifest()
    man.metadata.depot_id = 1
    man.metadata.gid_manifest = 1
    for name, size, sha in files:
        mapping = man.payload.mappings.add()
        mapping.filename = name + "\x00"
        mapping.size = size
        mapping.sha_content = sha
    return man.serialize()


def _encrypted_manifest(name, key_bytes):
    import base64

    from steam.core.crypto import symmetric_encrypt
    from steam.core.manifest import DepotManifest

    man = DepotManifest()
    man.metadata.depot_id = 101
    man.metadata.gid_manifest = 1
    mapping = man.payload.mappings.add()
    mapping.filename = base64.b64encode(
        symmetric_encrypt(name.encode(), key_bytes)
    ).decode()
    mapping.size = 3
    mapping.sha_content = b"e" * 20
    man.metadata.filenames_encrypted = True
    return man.serialize()


class AttributionTests(unittest.TestCase):
    def _bundle(self, tmp, members):
        install = tmp / "install"
        install.mkdir(parents=True, exist_ok=True)
        bundle = tmp / "bundle.zip"
        _write_bundle(bundle, members)
        return str(install), str(bundle)

    def test_multi_depot_attribution_last_match_wins(self):
        def fake_omega(*_a, **_kw):
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": False,
                    "total_files": 5,
                    "ok_files": 2,
                    "verified_bytes": 10,
                    "missing": ["gone.txt"],
                    "size_mismatch": [],
                    "corrupt": ["data.bin"],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._bundle(
                Path(tmp),
                {
                    "101_1.manifest": _real_manifest(
                        [
                            ("a.txt", 1, b"a" * 20),
                            ("gone.txt", 1, b"g" * 20),
                            ("data.bin", 1, b"d" * 20),
                        ]
                    ),
                    "102_2.manifest": _real_manifest(
                        [("b.txt", 1, b"b" * 20), ("data.bin", 1, b"d" * 20)]
                    ),
                    "103_3.manifest": _real_manifest([("c.txt", 1, b"c" * 20)]),
                },
            )
            with _fake_dkm({}), patch("core.omega_query.omega_verify", fake_omega):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"101": "1", "102": "2", "103": "3"}
                )

        self.assertIsNotNone(result)
        self.assertEqual(result.missing, ("gone.txt",))
        self.assertEqual(result.corrupt, ("data.bin",))
        self.assertEqual(
            result.missing_by_depot,
            {"101": ("gone.txt",), "102": (), "103": ()},
        )
        # data.bin exists in 101 and 102; LAST target in order wins.
        self.assertEqual(
            result.corrupt_by_depot,
            {"101": (), "102": ("data.bin",), "103": ()},
        )
        self.assertEqual(
            result.affected_files_by_depot(),
            {"101": ("gone.txt",), "102": ("data.bin",), "103": ()},
        )

    def test_file_sizes_from_attributed_depots(self):
        def fake_omega(*_a, **_kw):
            return OmegaQueryResult(
                ok=True,
                data={
                    "finding_depots": {"gone.txt": 101, "data.bin": 101},
                    "intact": False,
                    "total_files": 5,
                    "ok_files": 3,
                    "verified_bytes": 10,
                    "missing": ["gone.txt"],
                    "size_mismatch": [],
                    "corrupt": ["data.bin"],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._bundle(
                Path(tmp),
                {
                    "101_1.manifest": _real_manifest(
                        [
                            ("a.txt", 10, b"a" * 20),
                            ("gone.txt", 111, b"g" * 20),
                            ("data.bin", 222, b"d" * 20),
                        ]
                    ),
                    "102_2.manifest": _real_manifest(
                        [("b.txt", 20, b"b" * 20), ("data.bin", 333, b"d" * 20)]
                    ),
                    "103_3.manifest": _real_manifest([("c.txt", 30, b"c" * 20)]),
                },
            )
            with _fake_dkm({}), patch("core.omega_query.omega_verify", fake_omega):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"101": "1", "102": "2", "103": "3"}
                )
        self.assertIsNotNone(result)
        # Durable ownership beats the last matching manifest (102, size 333).
        self.assertEqual(result.corrupt_by_depot["101"], ("data.bin",))
        self.assertEqual(result.file_sizes, {"gone.txt": 111, "data.bin": 222})

    def test_unattributed_path_falls_back_to_all_targets(self):
        def fake_omega(*_a, **_kw):
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": False,
                    "total_files": 4,
                    "ok_files": 1,
                    "verified_bytes": 0,
                    "missing": ["gone.txt"],
                    "size_mismatch": [],
                    "corrupt": ["data.bin", "nowhere.bin"],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._bundle(
                Path(tmp),
                {
                    "101_1.manifest": _real_manifest(
                        [("gone.txt", 1, b"g" * 20), ("data.bin", 1, b"d" * 20)]
                    ),
                    "102_2.manifest": b"not-a-manifest",  # unparseable
                    "103_3.manifest": _real_manifest([("c.txt", 1, b"c" * 20)]),
                },
            )
            with _fake_dkm({}), patch(
                "core.omega_query.omega_verify", fake_omega
            ), self.assertLogs(level="DEBUG") as logs:
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"101": "1", "102": "2", "103": "3"}
                )

        self.assertIsNotNone(result)
        # gone.txt only in 101; data.bin only in 101 (102 unparseable);
        # nowhere.bin in no manifest -> fail-safe onto every target.
        self.assertEqual(
            result.corrupt_by_depot,
            {
                "101": ("data.bin", "nowhere.bin"),
                "102": ("nowhere.bin",),
                "103": ("nowhere.bin",),
            },
        )
        self.assertEqual(
            result.missing_by_depot,
            {"101": ("gone.txt",), "102": (), "103": ()},
        )
        joined = "\n".join(logs.output)
        self.assertIn("not in any target manifest", joined)

    def test_encrypted_manifest_attribution_with_key(self):
        key_bytes = bytes([0x5A] * 32)
        enc_bytes = _encrypted_manifest("dir\\enc.txt", key_bytes)

        def fake_omega(*_a, **_kw):
            return OmegaQueryResult(
                ok=True,
                data={
                    "intact": False,
                    "total_files": 1,
                    "ok_files": 0,
                    "verified_bytes": 3,
                    "missing": [],
                    "size_mismatch": [],
                    "corrupt": ["dir/enc.txt"],
                    "symlink_mismatch": [],
                },
                returncode=0,
            )

        with tempfile.TemporaryDirectory() as tmp:
            install, bundle = self._bundle(
                Path(tmp), {"101_1.manifest": enc_bytes}
            )
            with _fake_dkm({"101": key_bytes.hex()}), patch(
                "core.omega_query.omega_verify", fake_omega
            ):
                result = run_readonly_verify_audit(
                    "480", install, bundle, {"101": "1"}
                )
        self.assertIsNotNone(result)
        self.assertEqual(result.corrupt_by_depot, {"101": ("dir/enc.txt",)})


class ByDepotHelperTests(unittest.TestCase):
    def test_dedup_order_and_empty_preservation(self):
        result = VerifyAuditResult(
            intact=False,
            total_files=0,
            ok_files=0,
            verified_bytes=0,
            missing_by_depot={"102": ("b.txt", "a.txt", "b.txt"), "101": ()},
            corrupt_by_depot={"103": ("c.txt",)},
        )
        self.assertEqual(
            result.missing_files_by_depot(),
            {"102": ("b.txt", "a.txt"), "101": ()},
        )
        affected = result.affected_files_by_depot()
        self.assertEqual(list(affected), ["102", "101", "103"])
        self.assertEqual(affected["102"], ("b.txt", "a.txt"))
        self.assertEqual(affected["101"], ())
        self.assertEqual(affected["103"], ("c.txt",))


class SessionByDepotStampTests(unittest.TestCase):
    def _session(self, host, auditor, game_data=None):
        gd = game_data if game_data is not None else {
            "appid": "480",
            "install_path": "/tmp/install",
            "branch": "public",
        }
        session = VerifySession(
            "480",
            "public",
            "Test Game",
            gd,
            "bundle.zip",
            host=host,
            resolver=FakeResolver(_local_outcome()),
            auditor=auditor,
        )
        return session, gd

    def test_repair_missing_stamps_both_keys_with_empty_sibling(self):
        host = FakeHost(answers=["repair_missing"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=2,
            verified_bytes=0,
            missing=("gone.txt",),
            corrupt=("bad.bin",),
            missing_by_depot={"101": ("gone.txt",), "102": ()},
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(gd["selected_files_list"], ["gone.txt"])
        self.assertEqual(
            gd["selected_files_by_depot"], {"101": ["gone.txt"], "102": []}
        )

    def test_repair_all_stamps_both_keys(self):
        host = FakeHost(answers=["repair_all"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=1,
            verified_bytes=0,
            missing=("gone.txt",),
            corrupt=("bad.bin",),
            missing_by_depot={"101": ("gone.txt",), "102": ()},
            corrupt_by_depot={"101": (), "102": ("bad.bin",)},
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(gd["selected_files_list"], ["gone.txt", "bad.bin"])
        self.assertEqual(
            gd["selected_files_by_depot"],
            {"101": ["gone.txt"], "102": ["bad.bin"]},
        )

    def test_full_pops_both_keys(self):
        host = FakeHost(answers=["full"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=2,
            ok_files=0,
            verified_bytes=0,
            corrupt=("bad.bin",),
        )
        gd = {
            "appid": "480",
            "install_path": "/tmp/install",
            "selected_files_list": ["stale.txt"],
            "selected_files_by_depot": {"101": ["stale.txt"]},
        }
        session, gd = self._session(
            host, auditor=lambda *a, **k: audit, game_data=gd
        )
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertNotIn("selected_files_list", gd)
        self.assertNotIn("selected_files_by_depot", gd)

    def test_cancel_pops_both_keys(self):
        host = FakeHost(answers=["cancel"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=2,
            ok_files=0,
            verified_bytes=0,
            corrupt=("bad.bin",),
        )
        gd = {
            "appid": "480",
            "install_path": "/tmp/install",
            "selected_files_list": ["stale.txt"],
            "selected_files_by_depot": {"101": ["stale.txt"]},
        }
        session, gd = self._session(
            host, auditor=lambda *a, **k: audit, game_data=gd
        )
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertNotIn("selected_files_list", gd)
        self.assertNotIn("selected_files_by_depot", gd)


PINNED_BID = "12345"
SNAPSHOT_GIDS = {"481": "222", "229006": "555"}


def _acf_text(buildid, depots, flags="4"):
    rows = "\n".join(
        f'\t\t"{did}"\n\t\t{{\n\t\t\t"manifest"\t\t"{gid}"\n\t\t\t"size"\t\t"1000"\n\t\t}}'
        for did, gid in depots.items()
    )
    return (
        '"AppState"\n{\n'
        '\t"appid"\t\t"480"\n'
        f'\t"buildid"\t\t"{buildid}"\n'
        f'\t"StateFlags"\t\t"{flags}"\n'
        '\t"InstalledDepots"\n\t{\n'
        f"{rows}\n"
        "\t}\n}\n"
    )


def _pinned_layout(tmp: Path):
    """<tmp>/lib/steamapps/common/Game + appmanifest_480.acf beside it."""
    lib = tmp / "lib"
    install = lib / "steamapps" / "common" / "Game"
    install.mkdir(parents=True)
    return lib, install


def _write_jobspec(install: Path, gids):
    omega = install / ".omega"
    omega.mkdir(parents=True, exist_ok=True)
    spec = {
        "schema_version": 1,
        "job_id": "j1",
        "status": "completed",
        "request": {
            "app_id": 480,
            "depots": [
                {"depot_id": int(did), "manifest_id": int(gid)}
                for did, gid in gids.items()
            ]
        },
    }
    (omega / "job.json").write_text(json.dumps(spec))


def _write_metadata(install: Path, buildid):
    dd = install / ".DepotDownloader"
    dd.mkdir(parents=True, exist_ok=True)
    (dd / "metadata.json").write_text(
        json.dumps({"appid": "480", "buildid": buildid})
    )


def _no_recorded_build():
    return patch("utils.build_identity.read_installed_build", return_value="")


class PinnedIdentityTests(unittest.TestCase):
    def test_matching_acf_and_jobspec(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, install = _pinned_layout(Path(tmp))
            (lib / "steamapps" / "appmanifest_480.acf").write_text(
                _acf_text(PINNED_BID, SNAPSHOT_GIDS)
            )
            _write_jobspec(install, SNAPSHOT_GIDS)
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertTrue(ok, reason)

    def test_jobspec_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertTrue(ok, reason)

    def test_failed_wrong_app_and_selective_job_identity(self):
        with tempfile.TemporaryDirectory() as tmp, _no_recorded_build():
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            path = install / ".omega/job.json"
            spec = json.loads(path.read_text())

            def accepted():
                path.write_text(json.dumps(spec))
                return verify_pinned_install_identity("480", install, PINNED_BID, SNAPSHOT_GIDS)[0]

            spec["status"] = "failed"
            self.assertFalse(accepted())
            spec["status"] = "completed"
            spec["request"]["app_id"] = 999
            self.assertFalse(accepted())
            spec["request"]["app_id"] = 480
            spec["request"]["filelist"] = "selective.txt"
            self.assertFalse(accepted())
            spec["request"]["depots"].pop()
            state = install / ".DepotDownloader/depot.json"
            state.parent.mkdir()
            depots = {d: {"manifest_id": int(g)} for d, g in SNAPSHOT_GIDS.items()}
            state.write_text(json.dumps({"depots": depots}))
            self.assertTrue(accepted())
            depots["481"]["installing"] = 999
            state.write_text(json.dumps({"depots": depots}))
            self.assertFalse(accepted())

    def test_acf_drift_caught_even_when_jobspec_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, install = _pinned_layout(Path(tmp))
            drifted = dict(SNAPSHOT_GIDS, **{"229006": "999"})
            (lib / "steamapps" / "appmanifest_480.acf").write_text(
                _acf_text(PINNED_BID, drifted)
            )
            _write_jobspec(install, SNAPSHOT_GIDS)
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertFalse(ok)
            self.assertIn("229006", reason)

    def test_acf_extra_depot(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, install = _pinned_layout(Path(tmp))
            extra = dict(SNAPSHOT_GIDS, **{"999": "111"})
            (lib / "steamapps" / "appmanifest_480.acf").write_text(
                _acf_text(PINNED_BID, extra)
            )
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertFalse(ok)
            self.assertIn("999", reason)

    def test_ddm_per_install_manifest_record_can_confirm_a_pin_without_omega(self):
        with tempfile.TemporaryDirectory() as tmp, _no_recorded_build():
            _, install = _pinned_layout(Path(tmp))
            _write_metadata(install, PINNED_BID)
            path = install / ".DepotDownloader/metadata.json"
            meta = dict(appid="480", buildid=PINNED_BID, selected_depots_list=list(SNAPSHOT_GIDS),
                        installed_manifests=dict(SNAPSHOT_GIDS))
            path.write_text(json.dumps(meta))
            self.assertEqual(verify_pinned_install_identity("480", install, PINNED_BID, SNAPSHOT_GIDS), (True, ""))
            meta["installed_manifests"]["481"] = "999"
            path.write_text(json.dumps(meta))
            self.assertFalse(verify_pinned_install_identity("480", install, PINNED_BID, SNAPSHOT_GIDS)[0])

    def test_metadata_only_cannot_confirm(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_metadata(install, PINNED_BID)
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertFalse(ok)
            self.assertIn("no per-depot", reason)

    def test_acf_buildid_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, install = _pinned_layout(Path(tmp))
            (lib / "steamapps" / "appmanifest_480.acf").write_text(
                _acf_text("99999", SNAPSHOT_GIDS)
            )
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertFalse(ok)
            self.assertIn("99999", reason)

    def test_metadata_buildid_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            _write_metadata(install, "77777")
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertFalse(ok)
            self.assertIn("77777", reason)

    def test_broken_acf_treated_absent_jobspec_decides(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib, install = _pinned_layout(Path(tmp))
            (lib / "steamapps" / "appmanifest_480.acf").write_text(
                _acf_text(PINNED_BID, {}, flags="4")
            )
            _write_jobspec(install, SNAPSHOT_GIDS)
            with _no_recorded_build():
                ok, reason = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, SNAPSHOT_GIDS
                )
            self.assertTrue(ok, reason)

    def test_empty_snapshot_and_bid_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            with _no_recorded_build():
                ok, _r = verify_pinned_install_identity(
                    "480", str(install), PINNED_BID, {}
                )
                self.assertFalse(ok)
                ok, _r = verify_pinned_install_identity(
                    "480", str(install), "", SNAPSHOT_GIDS
                )
                self.assertFalse(ok)
                ok, _r = verify_pinned_install_identity(
                    "480", str(install), "0", SNAPSHOT_GIDS
                )
                self.assertFalse(ok)

    def test_rebuilding_bundle_rejects_redirected_cache(self):
        from core.verify_flow import ensure_bundle_zip

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "game"
            install.mkdir()
            (root / "481_222.manifest").write_bytes(b"outside")
            (install / ".DepotDownloader").symlink_to(root)
            bundle = root / "cache.zip"
            with patch("core.morrenus_api.get_manifest_zip_path", return_value=bundle):
                self.assertIsNone(ensure_bundle_zip("480", "public", install, SNAPSHOT_GIDS))
                self.assertFalse(bundle.exists())

    def test_snapshot_zip_gids_basename_and_garbage(self):
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "accela_fetch_480_build_12345.zip"
            _write_bundle(
                zpath,
                {
                    "481_222.manifest": b"A",
                    "nested/229006_555.manifest": b"B",
                    "480.lua": b"lua",
                },
            )
            self.assertEqual(read_snapshot_zip_gids(str(zpath)), SNAPSHOT_GIDS)
            bad = Path(tmp) / "bad.zip"
            bad.write_bytes(b"not a zip")
            self.assertEqual(read_snapshot_zip_gids(str(bad)), {})
            self.assertEqual(read_snapshot_zip_gids(str(Path(tmp) / "missing.zip")), {})


class ResolvePinnedOutcomeTests(unittest.TestCase):
    def _snapshot_zip(self, tmp: Path):
        zpath = tmp / f"accela_fetch_480_build_{PINNED_BID}.zip"
        _write_bundle(
            zpath,
            {
                "481_222.manifest": b"A",
                "229006_555.manifest": b"B",
            },
        )
        return zpath

    def test_happy_pinned_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            zpath = self._snapshot_zip(Path(tmp))
            with _no_recorded_build():
                outcome = resolve_pinned_verify_outcome(
                    "480", PINNED_BID, str(zpath), str(install)
                )
            self.assertEqual(outcome.kind, PINNED)
            self.assertEqual(outcome.local_zip, str(zpath))
            self.assertEqual(outcome.target_gids, SNAPSHOT_GIDS)
            self.assertEqual(outcome.live_gids, SNAPSHOT_GIDS)
            self.assertIn(PINNED_BID, outcome.source_label)

    def test_missing_zip_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            outcome = resolve_pinned_verify_outcome(
                "480", PINNED_BID, str(Path(tmp) / "nope.zip"), str(install)
            )
            self.assertEqual(outcome.kind, ERROR)
            self.assertTrue(outcome.error)

    def test_identity_mismatch_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, dict(SNAPSHOT_GIDS, **{"481": "333"}))
            zpath = self._snapshot_zip(Path(tmp))
            with _no_recorded_build():
                outcome = resolve_pinned_verify_outcome(
                    "480", PINNED_BID, str(zpath), str(install)
                )
            self.assertEqual(outcome.kind, ERROR)
            self.assertIn("481", outcome.error)


def _pinned_outcome():
    return VerifyOutcome(
        PINNED,
        local_zip="pinned.zip",
        live_gids={"481": "222"},
        target_gids={"481": "222"},
        source_label=f"pinned build {PINNED_BID}",
    )


class VerifySessionPinnedTests(unittest.TestCase):
    def _session(self, host, auditor):
        gd = {
            "appid": "480",
            "install_path": "/tmp/install",
            "branch": "public",
            "selected_files_list": ["stale.txt"],
        }
        session = VerifySession(
            "480",
            "public",
            "Test Game",
            gd,
            "pinned.zip",
            host=host,
            resolver=FakeResolver(_pinned_outcome()),
            auditor=auditor,
        )
        return session, gd

    def test_intact_done_no_submit_stamps_retained(self):
        host = FakeHost(answers=["done"])
        audit = VerifyAuditResult(intact=True, total_files=3, ok_files=3, verified_bytes=10)
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(host.cancelled, 1)
        self.assertTrue(gd["_pin_build"])
        self.assertTrue(gd["_is_rollback"])
        self.assertEqual(gd["_verify_target_gids"], {"481": "222"})
        self.assertEqual(host.warnings, [])

    def test_intact_full_submits_with_pin_stamps(self):
        host = FakeHost(answers=["full"])
        audit = VerifyAuditResult(intact=True, total_files=1, ok_files=1, verified_bytes=10)
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(host.submitted[0][0], "pinned.zip")
        self.assertTrue(gd["_pin_build"])
        self.assertTrue(gd["_is_rollback"])
        self.assertNotIn("selected_files_list", gd)

    def test_repair_missing_stamps_and_pin_retained(self):
        host = FakeHost(answers=["repair_missing"])
        audit = VerifyAuditResult(
            intact=False,
            total_files=5,
            ok_files=2,
            verified_bytes=0,
            missing=("gone.txt",),
            corrupt=("bad.bin",),
            missing_by_depot={"481": ("gone.txt",)},
        )
        session, gd = self._session(host, auditor=lambda *a, **k: audit)
        session.start()
        self.assertEqual(len(host.submitted), 1)
        self.assertEqual(gd["selected_files_list"], ["gone.txt"])
        self.assertTrue(gd["_pin_build"])
        self.assertTrue(gd["_is_rollback"])

    def test_no_auditor_fail_closed_no_submit(self):
        host = FakeHost()
        session, gd = self._session(host, auditor=None)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(len(host.warnings), 1)
        self.assertEqual(host.warnings[0][0], "Pinned Verify Unavailable")
        self.assertTrue(gd["_pin_build"])

    def test_auditor_none_result_fail_closed(self):
        host = FakeHost()
        session, _gd = self._session(host, auditor=lambda *a, **k: None)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(len(host.warnings), 1)
        self.assertEqual(host.warnings[0][0], "Pinned Verify Unavailable")

    def test_auditor_crash_fail_closed(self):
        host = FakeHost()

        def boom(*a, **k):
            raise RuntimeError("auditor exploded")

        session, _gd = self._session(host, auditor=boom)
        session.start()
        self.assertEqual(host.submitted, [])
        self.assertEqual(len(host.warnings), 1)
        self.assertEqual(host.warnings[0][0], "Pinned Verify Unavailable")


class _StubSettings:
    def __init__(self, pinned_bid=""):
        self._pinned_bid = pinned_bid
        self.sets = {}

    def value(self, key, default=None, type=None):
        if key == "pin_build/480":
            return True
        if key == "pinned_build_id/480":
            return self._pinned_bid
        return default

    def setValue(self, key, val):
        self.sets[key] = val


def _actions_instance(pinned_bid=""):
    fake = object.__new__(library_actions.LibraryActionsMixin)
    fake.settings = _StubSettings(pinned_bid=pinned_bid)
    fake._active_fetches = set()
    fake._dismiss_steam_loading_overlay = lambda: None
    return fake


class PinnedRoutingTests(unittest.TestCase):
    def test_pinned_verify_routes_to_pinned_session(self):
        fake = _actions_instance()
        routed = []
        fake._start_pinned_verify_session = lambda *a, **k: routed.append((a, k))
        fake._submit_job = lambda *a, **k: self.fail("classic submit must not run")
        gd = {
            "appid": "480",
            "game_name": "Test",
            "pinned_build_id": PINNED_BID,
        }
        with patch(
            "utils.kuroko.categories.cdn_requires_route", return_value=False
        ), patch.object(library_actions.ThemedMessageBox, "warning") as warn:
            fake._fetch_game_manifest(gd, None, branch="public", is_verify=True)
        self.assertEqual(len(routed), 1)
        args, _kwargs = routed[0]
        self.assertEqual(args[0], "480")
        self.assertEqual(args[1], "public")
        self.assertEqual(args[5], PINNED_BID)
        self.assertTrue(
            str(args[6]).endswith(f"accela_fetch_480_build_{PINNED_BID}.zip"),
            args[6],
        )
        warn.assert_not_called()

    def test_pinned_not_verify_keeps_classic_path(self):
        fake = _actions_instance()
        routed = []
        downloads = []
        fake._start_pinned_verify_session = lambda *a, **k: routed.append(a)
        fake._submit_job = lambda *a, **k: self.fail("unexpected submit")
        fake._handle_download_manifest = lambda *a, **k: downloads.append(a)
        fake._is_manifest_fresh = lambda *a, **k: False
        with tempfile.TemporaryDirectory() as tmp:
            missing_zip = Path(tmp) / "accela_fetch_480.zip"
            gd = {
                "appid": "480",
                "game_name": "Test",
                "pinned_build_id": PINNED_BID,
            }
            with patch(
                "utils.kuroko.categories.cdn_requires_route", return_value=False
            ), patch.object(
                library_actions.morrenus_api,
                "get_manifest_zip_path",
                return_value=missing_zip,
            ):
                fake._fetch_game_manifest(gd, None, branch="public", is_verify=False)
        self.assertEqual(routed, [])
        self.assertEqual(len(downloads), 1)

    def test_start_pinned_missing_zip_fails_closed(self):
        fake = _actions_instance()
        cancelled = []
        fake._cancel_verify_fetch = lambda app_id, dialog: cancelled.append(app_id)
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "Game"
            install.mkdir()
            with patch.object(
                library_actions,
                "_resolve_verify_install_dir",
                return_value=str(install),
            ), patch.object(
                library_actions.ThemedMessageBox, "warning"
            ) as warn, patch("core.verify_flow.VerifySession") as session_cls:
                fake._start_pinned_verify_session(
                    "480",
                    "public",
                    "Test",
                    {"appid": "480"},
                    None,
                    PINNED_BID,
                    str(Path(tmp) / "nope.zip"),
                )
            session_cls.assert_not_called()
            self.assertEqual(warn.call_count, 1)
            self.assertEqual(warn.call_args.args[1], "Pinned Verify Unavailable")
            self.assertEqual(cancelled, ["480"])

    def test_start_pinned_happy_captures_session(self):
        fake = _actions_instance()
        fake._cancel_verify_fetch = lambda *a, **k: self.fail(
            "fail-closed cleanup must not run on the happy path"
        )
        captured = {}

        class FakeSession:
            def __init__(self, *args, **kwargs):
                captured["args"] = args
                captured["kwargs"] = kwargs

            def start(self):
                captured["started"] = True

        with tempfile.TemporaryDirectory() as tmp:
            _lib, install = _pinned_layout(Path(tmp))
            _write_jobspec(install, SNAPSHOT_GIDS)
            zpath = Path(tmp) / f"accela_fetch_480_build_{PINNED_BID}.zip"
            _write_bundle(
                zpath,
                {"481_222.manifest": b"A", "229006_555.manifest": b"B"},
            )
            with patch.object(
                library_actions,
                "_resolve_verify_install_dir",
                return_value=str(install),
            ), _no_recorded_build(), patch(
                "core.verify_flow.VerifySession", FakeSession
            ), patch(
                "core.verify_flow.run_readonly_verify_audit", return_value=None
            ) as audit:
                fake._start_pinned_verify_session(
                    "480",
                    "public",
                    "Test",
                    {"appid": "480"},
                    None,
                    PINNED_BID,
                    str(zpath),
                )
            self.assertTrue(captured.get("started"))
            self.assertTrue(callable(captured["kwargs"]["auditor"]))
            captured["kwargs"]["auditor"](
                "480", str(install), str(zpath), SNAPSHOT_GIDS, cancel_event=None
            )
            audit.assert_called_once()
            _args, kwargs = audit.call_args
            self.assertIsNone(kwargs["cancel_event"])
            self.assertTrue(callable(kwargs["on_progress"]))
            self.assertEqual(captured["args"][4], str(zpath))
            resolver = captured["kwargs"]["resolver"]
            with _no_recorded_build():
                outcome = resolver("480", "public", str(zpath), str(install))
            self.assertEqual(outcome.kind, PINNED)
            self.assertEqual(outcome.target_gids, SNAPSHOT_GIDS)


class VerifyProgressFormatTests(unittest.TestCase):
    GIB = 1024 ** 3

    def test_percent_capped_at_99_and_file_fallback(self):
        fmt = library_actions._format_verify_progress
        self.assertEqual(fmt({"bytes_checked": 512, "bytes_total": 1024})[0], 50)
        self.assertEqual(fmt({"bytes_checked": 1024, "bytes_total": 1024})[0], 99)
        self.assertEqual(
            fmt(
                {
                    "bytes_checked": 0,
                    "bytes_total": 0,
                    "files_checked": 1,
                    "files_total": 4,
                }
            )[0],
            25,
        )
        self.assertEqual(fmt({})[0], 0)

    def test_label_reports_size_files_speed_eta_and_findings(self):
        event = {
            "files_checked": 10,
            "files_total": 20,
            "bytes_checked": self.GIB,
            "bytes_total": 4 * self.GIB,
            "hashed_bytes": self.GIB,
            "missing": 2,
            "corrupt": 1,
            "elapsed_ms": 1000,
        }
        percent, label = library_actions._format_verify_progress(
            event, speed_bps=100 * 1024 ** 2
        )
        self.assertEqual(percent, 25)
        self.assertIn("10 / 20 files", label)
        self.assertIn("1.00 GiB / 4.00 GiB", label)
        self.assertIn("100 MiB/s", label)
        self.assertIn("ETA ", label)
        self.assertIn("2 missing", label)
        self.assertIn("1 corrupt", label)

    def test_label_omits_unknown_speed_and_zero_findings(self):
        _percent, label = library_actions._format_verify_progress(
            {"files_checked": 1, "files_total": 2, "bytes_checked": 1, "bytes_total": 2}
        )
        self.assertNotIn("MiB/s", label)
        self.assertNotIn("ETA", label)
        self.assertNotIn("missing", label)
        self.assertNotIn("corrupt", label)


if __name__ == "__main__":
    unittest.main(verbosity=2)
