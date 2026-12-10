#!/usr/bin/env python3
"""Test resolving depots that only ever come up as "Depot <n>".

A manifest bundle can contain depots belonging to a child app the base
app's SteamCMD/PICS data never lists - soundtrack albums are the common
case (App 4150720's bundle carries depots 5614661/5614662 of the
5614660 soundtrack album, while listofdlc only names the 5614680 artbook
DLC). ``core.steam_api.resolve_unresolved_depot_names`` resolves those
through the Store's child list plus SteamCMD child info.

Two properties matter on top of the happy path:

* the gate: with no unresolved depot ids it must make no network calls
  at all, and callers only pass depots still showing as placeholders;
* the plugin contract: records carry the fields the depot selector's
  classification already reads (name, dlcappid, is_dlc, language), so
  soundtrack hiding, [DLC]/[SOUNDTRACK] tags and language badges apply
  to resolved depots exactly as to depots named by any other source.

All network hops are injected fakes - no Steam, no store, no display.

    python3 scripts/test_placeholder_depot_resolution.py
"""
import sys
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


def never_call(*_args, **_kwargs):
    raise AssertionError("resolver must not consult the network here")


def fake_child_infos(ids):
    """SteamCMD-shaped info for the 4150720 child apps (fixture data)."""
    infos = {
        "5614660": {
            "name": "PUKEY GODDESS SHOT TRICK SOUNDTRACK",
            "releasestate": "released",
            "depots": {
                "5614661": {
                    "name": None,
                    "oslist": "windows",
                    "osarch": "64",
                    "language": None,
                    "size": "93357888",
                },
                "5614662": {
                    "name": None,
                    "oslist": "windows",
                    "osarch": None,
                    "language": "english",
                    "size": "1181871061",
                },
            },
        },
        "5614680": {
            "name": "PUKEY GODDESS SHOT TRICK - DIGITAL ARTWORKS",
            "releasestate": "released",
            "depots": {
                "5614680": {
                    "name": None,
                    "oslist": None,
                    "osarch": None,
                    "language": None,
                    "size": "303965571",
                }
            },
        },
    }
    return {i: infos[i] for i in ids if i in infos}


def main() -> int:
    from core import steam_api
    from ui.dialogs.depot_selection import depot_metadata as dm
    from ui.dialogs.depot_selection.rules import is_bonus_or_media_depot
    from utils.depot_tag_helpers import format_depot_row_label

    print("=== gate: nothing unresolved, no network ===")
    out = steam_api.resolve_unresolved_depot_names(
        "4150720", [], _store_children=never_call, _child_info_fetcher=never_call
    )
    check(out == {}, "empty depot list resolves nothing")
    out = steam_api.resolve_unresolved_depot_names(
        "4150720", ["not-a-depot", None], _store_children=never_call,
        _child_info_fetcher=never_call,
    )
    check(out == {}, "non-numeric ids are filtered before any lookup")

    print("=== resolving the 4150720 soundtrack depots ===")
    records = steam_api.resolve_unresolved_depot_names(
        "4150720",
        ["5614661", "5614662"],
        save_to_db=False,
        _store_children=lambda _appid: ["5614680", "5614660"],
        _child_info_fetcher=fake_child_infos,
    )
    check(sorted(records) == ["5614661", "5614662"],
          "only the requested placeholder depots are resolved")
    check(records["5614661"]["name"] == "[DLC 5614660] PUKEY GODDESS SHOT TRICK SOUNDTRACK",
          "missing child depot name is synthesised with its [DLC id] tag")
    check(records["5614662"]["dlcappid"] == "5614660",
          "the owning child app is recorded")
    check(records["5614662"]["is_dlc"] is True, "child depots are marked DLC")
    check(records["5614662"]["language"] == "english",
          "child depot language is carried through")
    check(records["5614661"]["size_bytes"] == 93357888,
          "child depot size is carried through in bytes")
    check(records["5614661"]["releasestate"] == "released",
          "child release state is carried through")

    print("=== names the child already has are kept ===")
    def named_infos(_ids):
        return {
            "9000": {
                "name": "Game JP Voice",
                "releasestate": "released",
                "depots": {
                    "9001": {"name": "Japanese Voice Pack", "language": "japanese",
                             "oslist": "windows", "size": "42"},
                    "9002": {"name": "Depot 9002", "language": None, "size": None},
                },
            }
        }

    named = steam_api.resolve_unresolved_depot_names(
        "8000", ["9001", "9002"], save_to_db=False,
        _store_children=lambda _a: ["9000"], _child_info_fetcher=named_infos,
    )
    check(named["9001"]["name"] == "Japanese Voice Pack",
          "a real child depot name is not overwritten")
    check(named["9001"]["language"] == "japanese", "its language is kept")
    check(named["9002"]["name"] == "[DLC 9000] Game JP Voice",
          "a placeholder child name is replaced, not trusted")

    def nameless_infos(_ids):
        return {"9100": {"depots": {"9101": {"name": None}}}}

    nameless = steam_api.resolve_unresolved_depot_names(
        "8000", ["9101"], save_to_db=False,
        _store_children=lambda _a: ["9100"], _child_info_fetcher=nameless_infos,
    )
    check(nameless["9101"]["name"] == "DLC 9100",
          "a child with no name at all still labels its depots")

    print("=== classification plugin: resolved depots behave like named ones ===")
    depots = {"5614662": {"desc": "Depot 5614662"}}
    check(dm.needs_name(depots["5614662"]) is True,
          "before merging the depot is a placeholder (the gate predicate)")
    dm.merge_enrichments(depots, records, base_appid="4150720")
    merged = depots["5614662"]
    check(dm.needs_name(merged) is False, "after merging it no longer needs a name")
    check(merged.get("is_dlc") is True, "the merge marks it as DLC")
    check(merged.get("dlcappid") == "5614660", "the merge carries the owning app id")
    check(merged.get("language") == "english", "the merge carries the language")
    check(is_bonus_or_media_depot(merged) is True,
          "soundtrack classification sees the resolved depot")
    label = format_depot_row_label("5614662", merged, merged.get("desc") or "", base_appid="4150720")
    check("[DLC]" in label, "row label gets the [DLC] badge")
    check("[SOUNDTRACK]" in label, "row label gets the [SOUNDTRACK] media tag")
    check("[EN]" in label, "row label gets the language badge")

    base_depots = {"4150721": {"desc": "Depot 4150721"}}
    dm.merge_enrichments(base_depots, records, base_appid="4150720")
    check(base_depots["4150721"] == {"desc": "Depot 4150721"},
          "records for other depots never touch the base depot")
    dm.merge_enrichments(
        base_depots,
        {"4150721": {"name": "PUKEY GODDESS SHOT TRICK", "is_dlc": False}},
        base_appid="4150720",
    )
    check(base_depots["4150721"]["desc"] == "PUKEY GODDESS SHOT TRICK",
          "a base depot record takes the game name without a DLC tag")
    check(base_depots["4150721"].get("is_dlc") is None,
          "a base depot is never marked DLC by a merge")

    print("=== store child list parsing ===")
    class _FakeResponse:
        status_code = 200

        def json(self):
            return {
                "4150720": {
                    "success": True,
                    "data": {"dlc": [5614660, 5614680, 4150720, "junk"]},
                }
            }

    original_get = steam_api.requests.get
    try:
        steam_api.requests.get = lambda *_a, **_k: _FakeResponse()
        children = steam_api._store_child_appids("4150720")
    finally:
        steam_api.requests.get = original_get
    check(children == ["5614660", "5614680"],
          "store dlc[] yields numeric child ids, excluding the base app itself")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL PLACEHOLDER DEPOT RESOLUTION TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
