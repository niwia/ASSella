#!/usr/bin/env python3
"""Stealth masking-scope categories: master x category-key truth table.

Pure settings logic (utils.kuroko.categories): no network, no lease.
Master OFF masks nothing; master ON reads each category key with its
module default (CDN True, live API/third-party False).

    QT_QPA_PLATFORM=offscreen python3 scripts/test_stealth_categories.py
"""
import atexit
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_TMPDIR_OBJ = tempfile.TemporaryDirectory(prefix="assella-categoriestest-")
_TMP = _TMPDIR_OBJ.name
atexit.register(_TMPDIR_OBJ.cleanup)
os.environ["HOME"] = _TMP
os.environ["XDG_CONFIG_HOME"] = _TMP
os.environ["XDG_DATA_HOME"] = _TMP
os.environ["XDG_CACHE_HOME"] = _TMP
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", _TMP)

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
    return bool(cond)


class FakeSettings:
    def __init__(self, values=None):
        self._v = dict(values or {})

    def value(self, key, default=None, type=None):
        v = self._v.get(key, default)
        if type is bool:
            return bool(v)
        return v

    def setValue(self, key, val):
        self._v[key] = val


def main() -> int:
    from utils.kuroko.categories import (
        CATEGORY_SETTINGS,
        Category,
        cdn_requires_route,
        is_category_masked,
    )

    print("=== defaults are wired to the documented keys ===")
    check(CATEGORY_SETTINGS[Category.CDN] == ("stealth_mask_cdn", True),
          "cdn -> stealth_mask_cdn default True")
    check(CATEGORY_SETTINGS[Category.LIVE_API] == ("stealth_mask_live_api", False),
          "live_api -> stealth_mask_live_api default False")
    check(CATEGORY_SETTINGS[Category.THIRD_PARTY] == ("stealth_mask_third_party", False),
          "third_party -> stealth_mask_third_party default False")
    check(Category.CDN.value == "cdn" and Category.LIVE_API.value == "live_api"
          and Category.THIRD_PARTY.value == "third_party",
          "enum values are cdn/live_api/third_party")

    print("=== truth table: master OFF masks nothing ===")
    for key_vals in ({}, {"stealth_mask_cdn": True, "stealth_mask_live_api": True,
                          "stealth_mask_third_party": True},
                     {"stealth_mask_cdn": False, "stealth_mask_live_api": False,
                      "stealth_mask_third_party": False}):
        s = FakeSettings({"enable_stealth_proxy": False, **key_vals})
        check(not is_category_masked(Category.CDN, settings=s)
              and not is_category_masked(Category.LIVE_API, settings=s)
              and not is_category_masked(Category.THIRD_PARTY, settings=s)
              and not cdn_requires_route(settings=s),
              f"master off + keys {sorted(key_vals.values())}: nothing masked")

    print("=== truth table: master ON reads each key / default ===")
    # Absent keys fall back to module defaults.
    s = FakeSettings({"enable_stealth_proxy": True})
    check(is_category_masked(Category.CDN, settings=s) is True
          and cdn_requires_route(settings=s) is True,
          "master on, cdn key absent: default True (routed)")
    check(is_category_masked(Category.LIVE_API, settings=s) is False,
          "master on, live key absent: default False")
    check(is_category_masked(Category.THIRD_PARTY, settings=s) is False,
          "master on, third-party key absent: default False")
    # Explicit values win over defaults, per category independently.
    for cat, key in ((Category.CDN, "stealth_mask_cdn"),
                     (Category.LIVE_API, "stealth_mask_live_api"),
                     (Category.THIRD_PARTY, "stealth_mask_third_party")):
        s_on = FakeSettings({"enable_stealth_proxy": True, key: True})
        s_off = FakeSettings({"enable_stealth_proxy": True, key: False})
        check(is_category_masked(cat, settings=s_on) is True,
              f"master on + {key}=True: {cat.value} masked")
        check(is_category_masked(cat, settings=s_off) is False,
              f"master on + {key}=False: {cat.value} unmasked")
    s = FakeSettings({"enable_stealth_proxy": True, "stealth_mask_cdn": False,
                      "stealth_mask_live_api": True, "stealth_mask_third_party": True})
    check(cdn_requires_route(settings=s) is False
          and is_category_masked(Category.LIVE_API, settings=s) is True
          and is_category_masked(Category.THIRD_PARTY, settings=s) is True,
          "categories are independent (cdn off, others on)")

    print("=== cdn_requires_route: master x mask_cdn ===")
    check(cdn_requires_route(settings=FakeSettings(
        {"enable_stealth_proxy": True, "stealth_mask_cdn": True})) is True,
        "on + mask on: route required")
    check(cdn_requires_route(settings=FakeSettings(
        {"enable_stealth_proxy": True, "stealth_mask_cdn": False})) is False,
        "on + mask off: direct legacy (no route)")
    check(cdn_requires_route(settings=FakeSettings(
        {"enable_stealth_proxy": False, "stealth_mask_cdn": True})) is False,
        "off + mask on: no route")
    check(cdn_requires_route(settings=FakeSettings({})) is False,
        "both absent: no route (master default False)")

    print("=== string categories and settings=None resolution ===")
    s = FakeSettings({"enable_stealth_proxy": True, "stealth_mask_live_api": True})
    check(is_category_masked("live_api", settings=s) is True
          and is_category_masked("cdn", settings=s) is True
          and is_category_masked("third_party", settings=s) is False,
          "plain string category values resolve like the enum")
    check(is_category_masked("bogus", settings=s) is False,
          "unknown category falls back to unmasked (never raises into a guard)")
    with patch("utils.settings.get_settings", lambda: s):
        check(is_category_masked(Category.LIVE_API) is True
              and cdn_requires_route() is True,
              "settings=None reads utils.settings.get_settings()")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL STEALTH CATEGORIES TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
