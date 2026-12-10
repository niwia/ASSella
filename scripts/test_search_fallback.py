#!/usr/bin/env python3
"""Test the Steam search fallback chain behind live search.

``core.manifest_provider._search_steam_community`` tries the Community
SearchApps endpoint first and falls back to Store search. Three failure
modes matter (all seen in the wild during live typing):

* the community host times out - every generation would burn a full
  connect timeout before the fallback, so the first timeout pauses the
  community endpoint and searches go straight to the Store;
* the community endpoint answers but with no matches - its index does
  not always agree with the Store's, so empty also falls back;
* both endpoints fail - the caller still gets the established
  ``{"error": ...}`` shape.

``requests.get`` is faked per host, so nothing touches the network.

    python3 scripts/test_search_fallback.py
"""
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


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


def community_results():
    return FakeResponse([{"appid": 4150720, "name": "PUKEY GODDESS SHOT TRICK"}])


def store_results():
    return FakeResponse({"items": [{"id": 4150720, "name": "Drunken Goddess Reflux"}]})


def main() -> int:
    import requests
    from core import manifest_provider as mp

    real_get = requests.get
    calls = []

    def install(handler):
        calls.clear()
        mp._COMMUNITY_DOWN_UNTIL = 0.0

        def fake_get(url, **kwargs):
            calls.append(url)
            return handler(url)

        requests.get = fake_get

    def restore():
        requests.get = real_get
        mp._COMMUNITY_DOWN_UNTIL = 0.0

    def host_of(url):
        return "community" if "steamcommunity.com" in url else "store"

    try:
        print("=== community answers with matches: no fallback ===")
        install(lambda url: community_results() if host_of(url) == "community" else store_results())
        out = mp._search_steam_community("Drunken God")
        check(out.get("results") and out["results"][0]["game_id"] == "4150720",
              "community results are returned")
        check([host_of(u) for u in calls] == ["community"],
              "the Store is not consulted")

        print("=== community answers empty: fall back to the Store ===")
        install(lambda url: FakeResponse([]) if host_of(url) == "community" else store_results())
        out = mp._search_steam_community("Drunken Goddess")
        check([host_of(u) for u in calls] == ["community", "store"],
              "an empty community result falls through to the Store")
        check(out.get("results") and out["results"][0]["game_name"] == "Drunken Goddess Reflux",
              "store results are returned")

        print("=== community times out: fall back, then stop trying it ===")
        def timeout_handler(url):
            if host_of(url) == "community":
                raise requests.exceptions.ConnectTimeout("Connection to steamcommunity.com timed out.")
            return store_results()

        install(timeout_handler)
        out = mp._search_steam_community("Drunken God")
        check([host_of(u) for u in calls] == ["community", "store"],
              "first timeout falls back to the Store")
        check(out.get("results"), "results still come back on the timeout generation")

        calls.clear()
        out = mp._search_steam_community("Drunken God")
        check([host_of(u) for u in calls] == ["store"],
              "while paused, searches skip the community endpoint entirely")
        check(mp._community_search_paused() is True, "the breaker reports paused")

        print("=== breaker expiry ===")
        mp._COMMUNITY_DOWN_UNTIL = time.time() - 1
        check(mp._community_search_paused() is False, "an expired pause no longer blocks")
        calls.clear()
        out = mp._search_steam_community("Drunken God")
        check(calls and host_of(calls[0]) == "community",
              "after expiry the community endpoint is tried again")

        print("=== both endpoints fail: established error shape ===")
        def dead_handler(url):
            raise requests.exceptions.ConnectTimeout("timed out")

        install(dead_handler)
        out = mp._search_steam_community("Drunken God")
        check(isinstance(out, dict) and "error" in out,
              "total failure returns an error dict, not an exception")
    finally:
        restore()

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL SEARCH FALLBACK TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
