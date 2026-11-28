#!/usr/bin/env python3
"""Golden-bundle matrix tests for bundle normalization, ZIP provenance, and cache decisions.

Hermetic: no network, no Qt, no real HOME writes.
    PYTHONPATH=src python3 scripts/test_bundle_matrix.py
"""

import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond: bool, label: str) -> bool:
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return cond


def _zip_bytes(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def main() -> int:
    from core.manifest_provider import read_bundle_provenance, write_bundle_provenance
    from core.providers.base import normalize_bundle
    from core import manifest_fetcher

    tmpdir = Path(tempfile.mkdtemp(prefix="assella-bundle-matrix-"))

    print("=== normalize_bundle golden matrix ===")
    cases = [
        ("flat.zip", _zip_bytes({"440.lua": "addappid(440)", "440_123.manifest": b"M"}), True),
        ("nested.zip", _zip_bytes({"440/440.lua": "addappid(440)", "440/sub/440_123.manifest": b"M"}), True),
        ("lua_only.zip", _zip_bytes({"440.lua": "-- comment\naddappid(440)"}), True),
        ("empty.zip", _zip_bytes({}), False),
        ("garbage.zip", b"<html>502 Bad Gateway</html>", False),
        ("zero_byte.zip", b"", False),
    ]

    for fname, payload, expect_ok in cases:
        p = tmpdir / fname
        p.write_bytes(payload)
        flat, err = normalize_bundle(p, "440", "public")
        if expect_ok:
            check(err is None and flat is not None and flat.is_file(), f"{fname}: accepted & normalized")
            with zipfile.ZipFile(flat, "r") as zf:
                names = zf.namelist()
            check(all("/" not in n for n in names), f"{fname}: all entries flattened to root")
        else:
            check(err is not None, f"{fname}: rejected ({err})")

    print("=== ZIP comment provenance (zero extra sidecar files) ===")
    prov_zip = tmpdir / "prov.zip"
    prov_zip.write_bytes(_zip_bytes({"620.lua": "addappid(620)"}))
    write_bundle_provenance(prov_zip, "luatools", "public")
    meta = read_bundle_provenance(prov_zip)
    check(meta.get("provider") == "luatools" and meta.get("branch") == "public", "provenance stored & read from ZIP comment")
    check(not (tmpdir / "prov.zip.meta").exists(), "no extra sidecar file created")

    print("=== verify_or_download_manifest cache decisions ===")
    fake_home = tmpdir / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    orig_home = os.environ.get("HOME")
    os.environ["HOME"] = str(fake_home)

    from core import morrenus_api
    orig_get_base = manifest_fetcher.get_base_path
    orig_dl = morrenus_api.download_manifest
    dl_calls = []

    try:
        base_dir = tmpdir / "base"
        manifests_dir = base_dir / "hubcap_manifests"
        manifests_dir.mkdir(parents=True, exist_ok=True)
        cache_zip = manifests_dir / "accela_fetch_99901.zip"
        manifest_fetcher.get_base_path = lambda: base_dir

        def _fake_dl(aid, branch="public", force_update=True):
            dl_calls.append((aid, branch))
            cache_zip.write_bytes(_zip_bytes({"99901.lua": "addappid(99901)"}))
            return str(cache_zip), None

        morrenus_api.download_manifest = _fake_dl

        # 1. Valid .lua-only cached zip should be reused without re-downloading
        cache_zip.write_bytes(_zip_bytes({"99901.lua": "addappid(99901)"}))
        dl_calls.clear()
        res, _, _ = manifest_fetcher.verify_or_download_manifest("99901", branch="public")
        check(res[0] == str(cache_zip) and res[1] is None, ".lua-only cached zip returned cleanly")
        check(len(dl_calls) == 0, ".lua-only cached zip did not trigger re-download")

        # 2. Zero-byte cached zip must be deleted and re-downloaded
        cache_zip.write_bytes(b"")
        dl_calls.clear()
        res, _, _ = manifest_fetcher.verify_or_download_manifest("99901", branch="public")
        check(len(dl_calls) == 1 and res[0] == str(cache_zip), "zero-byte cached zip triggered fresh download")

        # 3. Garbage non-zip cached file must be deleted and re-downloaded
        cache_zip.write_bytes(b"not-a-zip")
        dl_calls.clear()
        res, _, _ = manifest_fetcher.verify_or_download_manifest("99901", branch="public")
        check(len(dl_calls) == 1 and res[0] == str(cache_zip), "corrupt cached zip triggered fresh download")

        # 4. Lua-only bundle whose GIDs match Steam must yield missing_for_fetch == []
        from utils.depot_utils import check_hubcap_vs_steam_depots
        lua_avail = {"999011": "51404006191264455"}
        steam_api_data = {
            "999011": {
                "name": "Base Content",
                "manifest_id": "51404006191264455",
                "manifests": {"public": {"gid": "51404006191264455"}},
                "is_dlc": False,
            }
        }
        comp = check_hubcap_vs_steam_depots(lua_avail, steam_api_data, app_id="99901", branch="public")
        check(comp.get("missing_for_fetch") == [], "lua-only bundle with matching GID yields missing_for_fetch == []")
        check(comp.get("is_up_to_date") is True, "lua-only bundle with matching GID is up_to_date")

        # 5. The ProcessZipTask baseline itself: GIDs count, missing GIDs stay missing.
        #    This is the seam that produced the 82s fetch storm: a .lua-only bundle
        #    has no .manifest files, so a file-presence baseline reports every depot
        #    as "missing" even though the LUA already knew each GID.
        from core.tasks.process_zip_task import build_available_depots

        filtered = [999011, 999012, 999013]
        baseline = build_available_depots(filtered, {'999011': '51404006191264455', '999013': 42})
        check(baseline == {'999011': '51404006191264455', '999013': '42'},
              'build_available_depots keeps GIDs and drops depots without one')
        check('999012' not in baseline, 'depot without a LUA GID is not treated as available')

        steam_two = {
            '999011': steam_api_data['999011'],
            '999012': {
                "name": "Missing Content",
                "manifest_id": "900000000000000001",
                "manifests": {"public": {"gid": "900000000000000001"}},
                "is_dlc": True,
            },
        }
        comp2 = check_hubcap_vs_steam_depots(
            build_available_depots([999011, 999012], {'999011': '51404006191264455'}),
            steam_two, app_id='99901', branch='public',
        )
        missing_ids = [str(m[0]) for m in comp2.get('missing_for_fetch') or []]
        check(missing_ids == ['999012'],
              'a depot the bundle has no GID for is still reported as missing')
    finally:
        manifest_fetcher.get_base_path = orig_get_base
        morrenus_api.download_manifest = orig_dl
        if orig_home is not None:
            os.environ["HOME"] = orig_home
        else:
            os.environ.pop("HOME", None)

    print(f"\n{PASSED} passed, {len(_failures)} failed.")
    return 1 if _failures else 0


if __name__ == "__main__":
    sys.exit(main())
