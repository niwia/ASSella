#!/usr/bin/env python3
"""Test the one Verify continuation session.

The Library dialog used to own eight methods that moved a Verify request
between local reuse, provider refresh, a quota-costing key-bundle fetch, an
offline retry and cancellation. Those transitions now live in
``core.verify_flow.VerifySession``. This suite drives that session with a
synchronous host and fake resolver, so every branch is exercised without Qt,
network access, or a real provider bundle.

    python3 scripts/test_verify_session.py
"""
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core.verify_flow import (  # noqa: E402
    ERROR,
    HUBCAP,
    HUBCAP_FULL,
    KEY_BUNDLE,
    LOCAL,
    OFFLINE,
    REFRESHED,
    VerifyOutcome,
    VerifySession,
    resolve_verify_outcome,
)

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return cond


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
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, app_id, branch, local_zip, install_path=None):
        self.calls.append((app_id, branch, local_zip))
        if not self.outcomes:
            raise AssertionError("resolver called more often than expected")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


_TEST_KEY = "1234567890abcdef" * 4


def _make_bundle(tmp):
    path = Path(tmp) / "accela_fetch_123.zip"
    path.write_bytes(b"not a real zip; the fake resolver never reads it")
    return str(path)


def _game_data():
    return {"appid": "123", "game_name": "Test Game", "branch": "public"}


def _session(tmp, host, resolver, local_zip=None, game_data=None):
    game_data = game_data if game_data is not None else _game_data()
    local_zip = local_zip if local_zip is not None else _make_bundle(tmp)
    session = VerifySession(
        "123", "public", "Test Game", game_data, local_zip, host=host,
        resolver=resolver,
    )
    return session, game_data, local_zip


def test_local_current_is_submitted():
    print("=== a matching local bundle goes straight to verify ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(LOCAL, local_zip=_make_bundle(tmp), live_gids={"10": "100"},
                          target_gids={"10": "100"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver)
        session.start()
        check(host.async_calls == 1, "the session resolves once in the background")
        check(host.submitted == [(local_zip, game_data)], "the local bundle is submitted")
        check(game_data["_verify_live_gids"] == {"10": "100"}, "live GIDs are stashed for stage 2")
        check(game_data["_verify_target_gids"] == {"10": "100"}, "required targets travel with the job")
        check(not host.asked, "no prompt is needed when the bundle matches")


def test_missing_bundle_still_resolves():
    print("=== a missing bundle resolves instead of fetching full ===")
    with tempfile.TemporaryDirectory() as tmp:
        missing = str(Path(tmp) / "missing.zip")
        host = FakeHost(["cancel"])
        resolver = FakeResolver(VerifyOutcome(OFFLINE, local_zip=missing))
        session, game_data, _ = _session(
            tmp, host, resolver, local_zip=missing
        )
        session.start()
        check(bool(resolver.calls), "a live lookup runs without a local bundle")
        check(not host.downloads, "no unconditional full-bundle fetch")
        check(host.async_calls == 1, "resolution is the only async step")
        check(host.asked[0].choices == (("Retry", "retry"), ("Cancel", "cancel")),
              "offline offers retry or cancel, never a stale local verify")




class _FakeKeyManager:
    def __init__(self, keys=None, token=None):
        self._keys = dict(keys or {})
        self._token = token

    def get_depot_keys(self, app_id):
        return dict(self._keys)

    def get_app_token(self, app_id):
        return self._token


def test_resolve_outcome_tiers():
    print("=== the moved resolver still maps every tier to its outcome ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        missing = str(Path(tmp) / "missing.zip")

        with patch("core.verify_flow.read_installed_gids", return_value={}), \
             patch("core.verify_flow.get_live_depots") as live:
            outcome = resolve_verify_outcome("123", "public", missing)
            check(outcome.kind == ERROR,
                  "no installed depot selection fails before any network lookup")
            check(not live.called, "the live lookup is skipped without installed targets")

        with patch("core.verify_flow.read_installed_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({}, {})):
            outcome = resolve_verify_outcome("123", "public", missing)
            check(outcome.kind == OFFLINE,
                  "a missing bundle with installed data but no live data resolves as offline")

        with patch("core.verify_flow.read_installed_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_keys", return_value={}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager({"10": _TEST_KEY})):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == LOCAL and outcome.live_gids == {"10": "100"},
                  "a current bundle resolves as local when its key is cached")
            check(outcome.target_gids == {"10": "100"},
                  "the installed target map travels with the local outcome")

        with patch("core.verify_flow.read_installed_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_keys", return_value={}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager()):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == KEY_BUNDLE,
                  "a covered bundle without any depot key asks for a key bundle")
            check(outcome.hubcap_needed == [("10", "100", "Depot 10")],
                  "the keyless covered depot is named in the prompt")
            check(outcome.target_gids == {"10": "100"},
                  "the covered keyless target still travels with the outcome")

        with patch("core.verify_flow.read_installed_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.read_bundle_keys", return_value={"10": _TEST_KEY}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager()):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == LOCAL,
                  "a key inside the bundle's LUA is enough to verify locally")

        with patch("core.verify_flow.read_installed_gids", return_value={"10": "90"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={"10": "90"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager({"10": _TEST_KEY})), \
             patch("core.verify_flow.refresh_via_provider",
                   return_value=(["10"], [("10", "cdn down")])) as refresh:
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == REFRESHED and outcome.failed == [("10", "cdn down")],
                  "a provider refresh carries its failures back")
            check(refresh.called, "the provider refresh actually runs")
            check(refresh.call_args.args[3][0]["current_manifest_id"] == "100",
                  "the refresh uses the live GID, not the stale cached one")
            check(outcome.target_gids == {"10": "100"},
                  "the installed target map survives a refresh failure")

        with patch("core.verify_flow.read_installed_gids",
                   return_value={"99": "1"}), \
             patch("core.verify_flow.read_bundle_gids", return_value={}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager({"10": _TEST_KEY})), \
             patch("core.verify_flow.refresh_via_provider", return_value=(["10"], [])):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == ERROR and "99" in outcome.error,
                  "unresolved installed depots fail closed")
        with patch("core.verify_flow.read_installed_gids",
                   return_value={"10": "100", "20": "190"}), \
             patch("core.verify_flow.read_bundle_gids",
                   return_value={"10": "100", "20": "190"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}, "20": {}}, {})), \
             patch("core.verify_flow.resolve_live_gids",
                   return_value={"10": "100", "20": "200"}), \
             patch("managers.depot_key_manager.DepotKeyManager",
                   return_value=_FakeKeyManager({"10": _TEST_KEY})):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == KEY_BUNDLE, "a missing key asks for a provider bundle")
            check(outcome.hubcap_needed == [("20", "200", "Depot 20")],
                  "only the keyless new depot is kept for the prompt")
            check(outcome.target_gids == {"10": "100", "20": "200"},
                  "both installed depots are required targets")

        # Placeholder / malformed keys must never make a bundle look usable.
        for bad_key in ("MISSING_KEY", "short", "UNKNOWN", "0"):
            with patch("core.verify_flow.read_installed_gids", return_value={"10": "100"}), \
                 patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
                 patch("core.verify_flow.extract_bundle_token", return_value=None), \
                 patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
                 patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
                 patch("core.verify_flow.read_bundle_keys", return_value={"10": bad_key}), \
                 patch("managers.depot_key_manager.DepotKeyManager",
                       return_value=_FakeKeyManager({"10": bad_key})):
                outcome = resolve_verify_outcome("123", "public", local_zip)
                check(outcome.kind == KEY_BUNDLE,
                      f"placeholder/invalid key {bad_key!r} triggers key-bundle prompt")

        # Only the first .lua member counts when validating bundle keys.
        import zipfile
        from core.verify_flow import read_bundle_keys
        multi_lua = Path(tmp) / "multi_lua.zip"
        with zipfile.ZipFile(multi_lua, "w") as zf:
            zf.writestr("01_main.lua", 'addappid(10, 0, "MISSING_KEY")\n')
            zf.writestr("02_extra.lua", f'addappid(10, 0, "{_TEST_KEY}")\n')
        parsed_multi = read_bundle_keys(multi_lua)
        check("10" not in parsed_multi,
              "read_bundle_keys ignores keys only present in later .lua members")


def test_offline_retry_then_local():
    print("=== offline Retry re-resolves before submitting ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        host = FakeHost(["retry"])
        resolver = FakeResolver(
            VerifyOutcome(OFFLINE, local_zip=local_zip),
            VerifyOutcome(LOCAL, local_zip=local_zip, live_gids={"10": "100"},
                          target_gids={"10": "100"}),
        )
        session, game_data, _ = _session(tmp, host, resolver, local_zip=local_zip)
        session.start()
        check(len(host.asked) == 1 and host.asked[0].kind == OFFLINE,
              "the offline prompt is shown first")
        check(host.asked[0].default == "retry", "retry is focused")
        check(len(resolver.calls) == 2, "Retry runs a second live lookup")
        check(host.submitted == [(local_zip, game_data)], "the retry result is submitted")
        check(host.cancelled == 0, "a retry is not a cancellation")


def test_offline_prompt_does_not_offer_local():
    print("=== offline verification cannot silently use a stale bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["cancel"])
        resolver = FakeResolver(VerifyOutcome(OFFLINE, local_zip=_make_bundle(tmp)))
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(host.asked[0].choices == (("Retry", "retry"), ("Cancel", "cancel")),
              "offline offers only Retry or Cancel")
        check(not host.submitted, "the local bundle is not submitted")
        check(host.cancelled == 1, "the fetch is cancelled")
        check("_verify_offline_accepted" not in game_data, "no stale acceptance is recorded")


def test_refresh_success_submits_local_bundle():
    print("=== a successful provider refresh submits the rewritten bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(REFRESHED, local_zip=_make_bundle(tmp), failed=[],
                          live_gids={"10": "100"}, target_gids={"10": "100"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver)
        session.start()
        check(host.submitted == [(local_zip, game_data)], "the refreshed bundle is submitted")
        check(game_data["_verify_live_gids"] == {"10": "100"}, "live GIDs are stashed")
        check(not host.asked, "no prompt follows a clean refresh")


def test_refresh_failure_warns_and_cancels():
    print("=== refresh failure cancels instead of accepting older depots ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(REFRESHED, local_zip=_make_bundle(tmp),
                          failed=[("20", "404")],
                          live_gids={"10": "100", "20": "200"},
                          target_gids={"10": "100", "20": "200"},
                          source_label="ManifestDeX")
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.warnings) == 1, "the refresh failure is surfaced")
        check("ManifestDeX" in host.warnings[0][1], "the active provider is named")
        check("404" in host.warnings[0][1], "the provider error is kept")
        check(not host.asked, "no pointless single-choice prompt is shown")
        check("_verify_live_gids" not in game_data, "no partial live-GID claim is recorded")
        check(not host.submitted and host.cancelled == 1, "the verify is cancelled")


def test_key_bundle_prompt_offers_only_complete_choices():
    print("=== approving a key-bundle fetch downloads the full bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["fetch"])
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=_make_bundle(tmp),
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"20": "200"},
                          target_gids={"20": "200"})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.asked) == 1 and host.asked[0].kind == HUBCAP,
              "the quota-costing key-bundle prompt is shown")
        check([value for _, value in host.asked[0].choices] ==
              ["fetch", "cancel"], "only complete verification choices are offered")
        check(not any(value == "without" for _, value in host.asked[0].choices),
              "no partial-refresh option is offered")
        check(host.downloads == [game_data], "the full-manifest path is used")
        check(game_data["_verify_target_gids"] == {"20": "200"},
              "installed targets guard the fetched bundle")
        check(game_data["_verify_live_gids"] == {"20": "200"},
              "live GIDs guard the fetched bundle against ingestion lag")
        check(not host.submitted, "the local bundle is not submitted")


def test_key_bundle_cancel_leaves_no_job():
    print("=== cancelling the key-bundle prompt leaves no job ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["cancel"])
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=_make_bundle(tmp),
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"20": "200"},
                          target_gids={"20": "200"})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(not host.downloads and not host.submitted, "no work is started")
        check(host.cancelled == 1, "the fetch is cancelled")


def test_empty_targets_fail_closed():
    print("=== a plan without installed targets is rejected ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(LOCAL, local_zip=_make_bundle(tmp),
                          live_gids={"10": "100"}, target_gids={})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.warnings) == 1 and host.warnings[0][0] == "Verify Failed",
              "the missing target map is surfaced")
        check(not host.submitted, "no unscoped verify job is submitted")
        check(host.cancelled == 1, "the fetch is cancelled")


def test_outcome_local_zip_is_submitted():
    print("=== the resolver's rewritten bundle is the one submitted ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        rewritten = str(Path(tmp) / "rewritten.zip")
        Path(rewritten).write_bytes(b"rewritten")
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(LOCAL, local_zip=rewritten, live_gids={"10": "100"},
                          target_gids={"10": "100"})
        )
        session, game_data, _ = _session(tmp, host, resolver, local_zip=local_zip)
        session.start()
        check(host.submitted == [(rewritten, game_data)],
              "the outcome bundle, not the session path, is submitted")


def test_resolution_exception_warns_and_cancels():
    print("=== a resolver exception becomes a warning and a clean cancel ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(RuntimeError("pics exploded"))
        session, _, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.warnings) == 1, "exactly one warning is shown")
        check(host.warnings and host.warnings[0][0] == "Verify Failed", "it is titled Verify Failed")
        check("pics exploded" in host.warnings[0][1], "the failure reason is kept")
        check(host.cancelled == 1, "the fetch is cancelled")
        check(not host.submitted and not host.downloads, "no job or download is started")


def test_error_outcome_warns_and_cancels():
    print("=== an explicit error outcome follows the same warning path ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(VerifyOutcome(ERROR, error="bad manifest"))
        session, _, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.warnings) == 1, "the error is surfaced")
        check("bad manifest" in host.warnings[0][1], "the detail is included")
        check(host.cancelled == 1, "the fetch is cancelled")


def test_offline_cancel_leaves_no_job():
    print("=== cancelling offline verify leaves no stale acceptance behind ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["cancel"])
        resolver = FakeResolver(VerifyOutcome(OFFLINE, local_zip=_make_bundle(tmp)))
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(host.cancelled == 1, "the fetch is cancelled")
        check(not host.submitted, "no verify job is submitted")
        check("_verify_offline_accepted" not in game_data, "the offline flag is not set")
        check(host.asked[0].choices == (("Retry", "retry"), ("Cancel", "cancel")),
              "the offline prompt has no stale-local choice")


def main() -> int:
    tests = [
        test_local_current_is_submitted,
        test_missing_bundle_still_resolves,
        test_resolve_outcome_tiers,
        test_offline_retry_then_local,
        test_offline_prompt_does_not_offer_local,
        test_refresh_success_submits_local_bundle,
        test_refresh_failure_warns_and_cancels,
        test_key_bundle_prompt_offers_only_complete_choices,
        test_key_bundle_cancel_leaves_no_job,
        test_empty_targets_fail_closed,
        test_outcome_local_zip_is_submitted,
        test_resolution_exception_warns_and_cancels,
        test_error_outcome_warns_and_cancels,
        test_offline_cancel_leaves_no_job,
    ]
    for test in tests:
        test()
        print()

    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for failure in _failures:
            print(f"  - {failure}")
        return 1
    print(f"ALL VERIFY SESSION TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
