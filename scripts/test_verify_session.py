#!/usr/bin/env python3
"""Test the one Verify continuation session.

The Library dialog used to own eight methods that moved a Verify request
between local reuse, provider refresh, a quota-costing Hubcap fetch, an
offline retry and cancellation. Those transitions now live in
``core.verify_flow.VerifySession``. This suite drives that session with a
synchronous host and fake resolver/refresher, so every branch is exercised
without Qt, network access, or a real Hubcap bundle.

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
    DOWNLOAD_FULL,
    ERROR,
    HUBCAP,
    HUBCAP_FULL,
    LOCAL,
    LOCAL_CURRENT,
    OFFLINE,
    PROVIDER_REFRESH,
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

    def __call__(self, app_id, branch, local_zip):
        self.calls.append((app_id, branch, local_zip))
        if not self.outcomes:
            raise AssertionError("resolver called more often than expected")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeRefresher:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, app_id, branch, local_zip, refreshable):
        self.calls.append((app_id, branch, local_zip, refreshable))
        if self.error:
            raise self.error


def _make_bundle(tmp):
    path = Path(tmp) / "accela_fetch_123.zip"
    path.write_bytes(b"not a real zip; the fake resolver never reads it")
    return str(path)


def _game_data():
    return {"appid": "123", "game_name": "Test Game", "branch": "public"}


def _session(tmp, host, resolver, refresher=None, local_zip=None, game_data=None):
    game_data = game_data if game_data is not None else _game_data()
    local_zip = local_zip if local_zip is not None else _make_bundle(tmp)
    session = VerifySession(
        "123", "public", "Test Game", game_data, local_zip, host=host,
        resolver=resolver, refresher=refresher or FakeRefresher(),
    )
    return session, game_data, local_zip


def test_local_current_is_submitted():
    print("=== a matching local bundle goes straight to verify ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(LOCAL, local_zip=_make_bundle(tmp), live_gids={"10": "100"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver)
        session.start()
        check(host.async_calls == 1, "the session resolves once in the background")
        check(host.submitted == [(local_zip, game_data)], "the local bundle is submitted")
        check(game_data["_verify_live_gids"] == {"10": "100"}, "live GIDs are stashed for stage 2")
        check(not host.asked, "no prompt is needed when the bundle matches")


def test_missing_bundle_fetches_full_manifest():
    print("=== a missing bundle falls back to a full manifest fetch ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver()
        session, game_data, _ = _session(
            tmp, host, resolver, local_zip=str(Path(tmp) / "missing.zip")
        )
        session.start()
        check(host.downloads == [game_data], "the full-manifest path is used")
        check(not resolver.calls, "no live lookup runs without a local bundle")
        check(host.async_calls == 0, "the full fetch is not delayed by an async step")




def test_resolve_outcome_tiers():
    print("=== the moved resolver still maps every tier to its outcome ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        missing = str(Path(tmp) / "missing.zip")
        check(resolve_verify_outcome("123", "public", missing).kind == DOWNLOAD_FULL,
              "a missing bundle resolves to a full download")

        with patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.decide_verify_source",
                   return_value=(LOCAL_CURRENT, [], [])), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == LOCAL and outcome.live_gids == {"10": "100"},
                  "a current bundle resolves as local")

        with patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({}, {})), \
             patch("core.verify_flow.decide_verify_source") as decide:
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == OFFLINE, "no live depots resolves as offline")
            check(not decide.called, "offline never reaches tier selection")

        refreshable = [{"depot_id": "10", "current_manifest_id": "100"}]
        with patch("core.verify_flow.read_bundle_gids", return_value={"10": "90"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.decide_verify_source",
                   return_value=(PROVIDER_REFRESH, refreshable, [])), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.refresh_via_provider",
                   return_value=(["10"], [("10", "cdn down")])) as refresh:
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == REFRESHED and outcome.failed == [("10", "cdn down")],
                  "a provider refresh carries its failures back")
            check(refresh.called, "the provider refresh actually runs")

        hubcap_needed = [("20", "200", "New Depot")]
        with patch("core.verify_flow.read_bundle_gids", return_value={"10": "100"}), \
             patch("core.verify_flow.extract_bundle_token", return_value=None), \
             patch("core.verify_flow.get_live_depots", return_value=({"10": {}}, {})), \
             patch("core.verify_flow.decide_verify_source",
                   return_value=(HUBCAP_FULL, [], hubcap_needed)), \
             patch("core.verify_flow.resolve_live_gids", return_value={"10": "100"}):
            outcome = resolve_verify_outcome("123", "public", local_zip)
            check(outcome.kind == HUBCAP and outcome.hubcap_needed == hubcap_needed,
                  "a Hubcap tier keeps the new depots for the prompt")

def test_offline_retry_then_local():
    print("=== offline Retry re-resolves before submitting ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        host = FakeHost(["retry"])
        resolver = FakeResolver(
            VerifyOutcome(OFFLINE, local_zip=local_zip),
            VerifyOutcome(LOCAL, local_zip=local_zip, live_gids={"10": "100"}),
        )
        session, game_data, _ = _session(tmp, host, resolver, local_zip=local_zip)
        session.start()
        check(len(host.asked) == 1 and host.asked[0].kind == OFFLINE,
              "the offline prompt is shown first")
        check(host.asked[0].default == "local", "the safe local choice is focused")
        check(len(resolver.calls) == 2, "Retry runs a second live lookup")
        check(host.submitted == [(local_zip, game_data)], "the retry result is submitted")
        check(host.cancelled == 0, "a retry is not a cancellation")


def test_offline_local_marks_accepted():
    print("=== offline local verify records that the user accepted staleness ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["local"])
        resolver = FakeResolver(VerifyOutcome(OFFLINE, local_zip=_make_bundle(tmp)))
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(game_data.get("_verify_offline_accepted") is True,
              "the offline acceptance flag is set")
        check(len(host.submitted) == 1, "the local bundle is submitted")
        check(host.cancelled == 0, "the fetch is not cancelled")


def test_refresh_success_submits_local_bundle():
    print("=== a successful provider refresh submits the rewritten bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost()
        resolver = FakeResolver(
            VerifyOutcome(REFRESHED, local_zip=_make_bundle(tmp), failed=[],
                          live_gids={"10": "100"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver)
        session.start()
        check(host.submitted == [(local_zip, game_data)], "the refreshed bundle is submitted")
        check(game_data["_verify_live_gids"] == {"10": "100"}, "live GIDs are stashed")
        check(not host.asked, "no prompt follows a clean refresh")


def test_refresh_failure_filters_failed_depots():
    print("=== refresh failure asks before accepting the older depots ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["local"])
        resolver = FakeResolver(
            VerifyOutcome(REFRESHED, local_zip=_make_bundle(tmp),
                          failed=[("20", "404")],
                          live_gids={"10": "100", "20": "200"})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.asked) == 1 and host.asked[0].kind == REFRESHED,
              "the refresh-failure prompt is shown")
        check(game_data["_verify_live_gids"] == {"10": "100"},
              "only the depots that refreshed successfully stay guarded")
        check(len(host.submitted) == 1, "the local bundle is submitted")


def test_refresh_failure_cancel_does_not_submit():
    print("=== cancelling after a refresh failure leaves the job unstarted ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["cancel"])
        resolver = FakeResolver(
            VerifyOutcome(REFRESHED, local_zip=_make_bundle(tmp),
                          failed=[("20", "404")], live_gids={"20": "200"})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(host.cancelled == 1, "the fetch is cancelled")
        check(not host.submitted, "no verify job is submitted")
        check("_verify_live_gids" not in game_data, "no partial live-GID claim is left behind")


def test_hubcap_fetch_stashes_gids_and_downloads():
    print("=== approving a Hubcap fetch downloads the full bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["fetch"])
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=_make_bundle(tmp), refreshable=[],
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"20": "200"})
        )
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(len(host.asked) == 1 and host.asked[0].kind == HUBCAP,
              "the quota-costing Hubcap prompt is shown")
        check([value for _, value in host.asked[0].choices] ==
              ["fetch", "without", "cancel"], "all three Hubcap choices are offered")
        check(host.downloads == [game_data], "the full-manifest path is used")
        check(game_data["_verify_live_gids"] == {"20": "200"},
              "live GIDs guard the Hubcap bundle against ingestion lag")
        check(not host.submitted, "the local bundle is not submitted")


def test_hubcap_without_new_refreshes_then_submits():
    print("=== 'without new depots' refreshes what it can, then verifies ===")
    with tempfile.TemporaryDirectory() as tmp:
        local_zip = _make_bundle(tmp)
        refreshable = [{"depot_id": "10", "current_manifest_id": "100"}]
        host = FakeHost(["without"])
        refresher = FakeRefresher()
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=local_zip, refreshable=refreshable,
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"10": "100", "20": "200"})
        )
        session, game_data, _ = _session(
            tmp, host, resolver, refresher=refresher, local_zip=local_zip
        )
        session.start()
        check(host.async_calls == 2, "resolution and refresh each run in the background")
        check(refresher.calls and refresher.calls[0][3] is refreshable,
              "the refreshable depots are passed to the provider")
        check(host.submitted == [(local_zip, game_data)], "the bundle is submitted after refresh")
        check(game_data["_verify_live_gids"] == {"10": "100", "20": "200"},
              "all live GIDs are stashed before the best-effort refresh")


def test_hubcap_without_new_without_refresh_submits_directly():
    print("=== 'without new depots' with nothing refreshable submits directly ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["without"])
        refresher = FakeRefresher()
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=_make_bundle(tmp), refreshable=[],
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"20": "200"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver, refresher=refresher)
        session.start()
        check(host.async_calls == 1, "no second async step is scheduled")
        check(not refresher.calls, "no pointless provider refresh runs")
        check(host.submitted == [(local_zip, game_data)], "the local bundle is submitted")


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


def test_refresh_exception_still_submits():
    print("=== a best-effort refresh failure still verifies the bundle ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["without"])
        refresher = FakeRefresher(error=RuntimeError("cdn down"))
        resolver = FakeResolver(
            VerifyOutcome(HUBCAP, local_zip=_make_bundle(tmp),
                          refreshable=[{"depot_id": "10"}],
                          hubcap_needed=[("20", "200", "New Depot")],
                          live_gids={"10": "100"})
        )
        session, game_data, local_zip = _session(tmp, host, resolver, refresher=refresher)
        session.start()
        check(len(refresher.calls) == 1, "the refresh was attempted")
        check(host.submitted == [(local_zip, game_data)], "verification still proceeds")
        check(host.cancelled == 0, "the refresh error is not fatal")


def test_offline_cancel_leaves_no_acceptance_flag():
    print("=== cancelling offline verify leaves no stale acceptance behind ===")
    with tempfile.TemporaryDirectory() as tmp:
        host = FakeHost(["cancel"])
        resolver = FakeResolver(VerifyOutcome(OFFLINE, local_zip=_make_bundle(tmp)))
        session, game_data, _ = _session(tmp, host, resolver)
        session.start()
        check(host.cancelled == 1, "the fetch is cancelled")
        check(not host.submitted, "no verify job is submitted")
        check("_verify_offline_accepted" not in game_data, "the offline flag is not set")


def main() -> int:
    tests = [
        test_local_current_is_submitted,
        test_missing_bundle_fetches_full_manifest,
        test_resolve_outcome_tiers,
        test_offline_retry_then_local,
        test_offline_local_marks_accepted,
        test_refresh_success_submits_local_bundle,
        test_refresh_failure_filters_failed_depots,
        test_refresh_failure_cancel_does_not_submit,
        test_hubcap_fetch_stashes_gids_and_downloads,
        test_hubcap_without_new_refreshes_then_submits,
        test_hubcap_without_new_without_refresh_submits_directly,
        test_resolution_exception_warns_and_cancels,
        test_error_outcome_warns_and_cancels,
        test_refresh_exception_still_submits,
        test_offline_cancel_leaves_no_acceptance_flag,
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
