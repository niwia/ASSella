#!/usr/bin/env python3
"""Stage 2 manifest checks: live per-depot GIDs beat the scalar cache."""
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from utils.manifest_verifier import verify_extracted_zip_manifest  # noqa: E402


class _Settings:
    def value(self, key, default="", type=str):
        return "999"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="manifestverify_"))
    parsed = {
        "manifests": {"10": "100", "20": "200"},
        "depots": {"10": {}, "20": {}},
    }
    failures = []

    def check(cond, label):
        print(f"  [{'ok' if cond else 'FAIL'}] {label}")
        if not cond:
            failures.append(label)

    with patch("utils.manifest_verifier.get_settings", return_value=_Settings()), \
         patch("utils.helpers.get_base_path", return_value=tmp):
        ok, reason = verify_extracted_zip_manifest(
            "123", parsed, expected_gids={"10": "100", "20": "200"}
        )
        check(ok, "a plan matching every live GID passes")

        ok, reason = verify_extracted_zip_manifest(
            "123", parsed, expected_gids={"10": "101", "20": "200"}
        )
        check(not ok and "10" in reason, "one stale depot is reported by id")

        ok, _ = verify_extracted_zip_manifest("123", parsed)
        check(not ok, "legacy scalar cache still acts as a fallback")

    print()
    if failures:
        print("FAILED: " + "; ".join(failures))
        return 1
    print("ALL MANIFEST VERIFIER TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())