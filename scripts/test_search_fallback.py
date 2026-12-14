#!/usr/bin/env python3
"""Test the Steam search fallback chain behind live search.

``core.manifest_provider._search_steam_community`` queries the Store
search first and falls back to the Community SearchApps endpoint.
The Store payload's badge metadata (type/platforms/controller/images)
must survive normalization with no extra HTTP requests. Failure modes
that matter:

* store answers - community is never consulted (zero extra requests);
* store has no matches - community SearchApps answers instead;
* community times out - breaker pauses it, searches stay store-only;
* both fail - the caller still gets the established error shape.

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
    return FakeResponse([{"appid": 4150720, "name": "PUKEY GODDESS SHOT TRICK", "logo": "logo.jpg"}])


def store_rich_results():
    return FakeResponse({
        "items": [
            {
                "id": 10,
                "name": "Cool Game",
                "type": "game",
                "platforms": {"windows": True, "mac": False, "linux": True},
                "controller_support": "full",
                "tiny_image": "https://example.test/tiny.jpg",
                "header_image": "https://example.test/header.jpg",
                "capsule": "https://example.test/capsule.jpg",
            },
            {"id": 20, "name": "Cool Game DLC", "type": "dlc"},
        ]
    })


def store_empty_results():
    return FakeResponse({"items": []})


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
        print("=== store answers first: metadata preserved, community untouched ===")
        install(lambda url: community_results() if host_of(url) == "community" else store_rich_results())
        out = mp._search_steam_community("Cool Game")
        check([host_of(u) for u in calls] == ["store"],
              "store is queried first and community is not consulted")
        results = out.get("results") or []
        check(len(results) == 2 and results[0]["game_id"] == "10" and results[0]["manifest_available"] is True,
              "existing game_id/game_name/manifest_available keys preserved")
        first = results[0] if results else {}
        check(first.get("type") == "game" and first.get("app_type") == "game", "type/app_type preserved")
        check(first.get("platforms") == {"windows": True, "mac": False, "linux": True}, "platforms preserved")
        check(first.get("controller_support") == "full", "controller_support preserved")
        check(first.get("tiny_image") == "https://example.test/tiny.jpg", "tiny_image preserved")
        check(first.get("header_image") == "https://example.test/header.jpg", "header_image preserved")
        check(first.get("capsule") == "https://example.test/capsule.jpg", "capsule preserved")
        check(results[1].get("type") == "dlc" and "platforms" not in results[1],
              "absent optional fields are omitted, not guessed")

        print("=== store empty: fall back to community SearchApps ===")
        install(lambda url: community_results() if host_of(url) == "community" else store_empty_results())
        out = mp._search_steam_community("Drunken God")
        check([host_of(u) for u in calls] == ["store", "community"],
              "an empty store result falls through to the community endpoint")
        check(out.get("results") and out["results"][0]["game_id"] == "4150720",
              "community results are returned")
        check(out["results"][0].get("header_image") == "logo.jpg",
              "SearchApps header_image mapping kept")
        check(mp._community_search_paused() is False, "a community list answer notes success")

        print("=== community times out: fall back, then stop trying it ===")
        def timeout_handler(url):
            if host_of(url) == "community":
                raise requests.exceptions.ConnectTimeout("Connection to steamcommunity.com timed out.")
            return store_empty_results()

        install(timeout_handler)
        out = mp._search_steam_community("Drunken God")
        check([host_of(u) for u in calls] == ["store", "community"],
              "first timeout falls back to the store result")
        check(isinstance(out, dict) and out.get("results") == [], "results still come back on the timeout generation")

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
        check([host_of(u) for u in calls] == ["store", "community"],
              "after expiry the community endpoint is tried again")

        print("=== both endpoints fail: established error shape ===")
        def dead_handler(url):
            raise requests.exceptions.ConnectTimeout("timed out")

        install(dead_handler)
        out = mp._search_steam_community("Drunken God")
        check([host_of(u) for u in calls] == ["store", "community"],
              "store is tried before the community endpoint on total failure")
        check(isinstance(out, dict) and "error" in out,
              "total failure returns an error dict, not an exception")
    finally:
        restore()

    print("=== ranking classification from explicit type ===")
    from utils.search_ranking import (
        build_search_item_meta,
        classify_content_type,
        is_blacklisted_result,
    )

    check(is_blacklisted_result({"game_name": "Cool Game", "app_type": "dlc"}) is True, "app_type=dlc blacklists a clean title")
    check(is_blacklisted_result({"game_name": "Cool Game", "type": "demo"}) is True, "type=demo blacklists a clean title")
    check(is_blacklisted_result({"game_name": "Cool Game", "app_type": "music"}) is True, "app_type=music blacklists a clean title")
    check(is_blacklisted_result({"game_name": "Cool Game DLC", "type": "game"}) is False, "explicit base-game type wins over title markers")
    check(is_blacklisted_result({"game_name": "Cool Game DLC"}) is True, "title-regex fallback unchanged without a type")
    check(classify_content_type({"app_type": "music"}, "Cool Game") == "Soundtrack", "music classifies as Soundtrack")
    check(classify_content_type({}, "Cool Game - Demo") == "Demo", "title demo marker classified without a type")

    meta = build_search_item_meta({
        "id": 10, "name": "Cool Game", "type": "dlc",
        "platforms": {"linux": True, "windows": True},
        "controller_support": "partial",
        "header_image": "h.jpg", "tiny_image": "t.jpg",
    })
    check(meta.get("type") == "dlc" and meta.get("app_type") == "dlc", "meta carries type/app_type")
    check(meta.get("platforms") == {"linux": True, "windows": True}, "meta carries platforms")
    check(meta.get("controller_support") == "partial", "meta carries controller_support")
    check(meta.get("header_image") == "h.jpg" and meta.get("tiny_image") == "t.jpg", "meta carries images")
    check(meta.get("is_dlc") is True and meta.get("is_demo") is False, "meta derives is_dlc/is_demo from type")
    bare = build_search_item_meta({"game_id": "10", "game_name": "Cool Game"})
    check("platforms" not in bare and bare.get("is_dlc") is False, "meta omits absent platforms instead of guessing")

    print("=== hubcap search forwards existing payload fields ===")
    from core.providers import hubcap_impl

    old_request = hubcap_impl._make_json_request
    hubcap_impl._make_json_request = lambda method, endpoint, params=None: {
        "results": [
            {"appid": 10, "name": "Cool Game", "header_image": "h.jpg", "uploaded_date": "2024-01-01", "type": "dlc"},
            {"appid": 11, "name": "Other Game", "app_type": "demo", "uploaded_at": "2024-02-02"},
        ],
        "total_matches": 2,
    }
    try:
        hubcap_out = hubcap_impl.search_games("Cool")
    finally:
        hubcap_impl._make_json_request = old_request
    hubcap_results = hubcap_out.get("results") or []
    check(hubcap_results[0].get("header_image") == "h.jpg", "hubcap header_image forwarded")
    check(hubcap_results[0].get("uploaded_date") == "2024-01-01", "hubcap uploaded_date forwarded")
    check(hubcap_results[0].get("app_type") == "dlc", "hubcap type mirrored to app_type")
    check(hubcap_results[1].get("type") == "demo", "hubcap app_type mirrored to type")
    check(hubcap_results[1].get("uploaded_date") == "2024-02-02", "hubcap uploaded_at forwarded as uploaded_date")
    check("header_image" not in hubcap_results[1], "hubcap header_image is not fabricated when absent")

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
