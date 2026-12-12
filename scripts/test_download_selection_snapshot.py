#!/usr/bin/env python3
"""Hermetic unit tests for utils.download_selection.

Pure-function seams only: no network, no temp dirs, no Qt, no real HOME.
Covers the frozen snapshot/apply contract: per-depot union with global
field priority, branch isolation, explicit-unknown build semantics,
pin/rollback independence, required-proxy OR, copy isolation, and
credential-safe fixed errors.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from utils.download_selection import (  # noqa: E402
    apply_accepted_selection,
    build_selection_snapshot,
    freeze_accepted_selection,
    positive_uint64_id,
)

SECRET_URL = "socks5h://alice:s3cret@127.0.0.1:1080/path"


def _selection(**overrides):
    sel = {
        "branch": "public",
        "build_id": "303",
        "targets": {"10": "333"},
        "require_proxy": False,
        "pinned": False,
    }
    sel.update(overrides)
    return sel


class TestPositiveUint64Id(unittest.TestCase):
    def test_valid_canonicalizes(self):
        self.assertEqual(positive_uint64_id(111), "111")
        self.assertEqual(positive_uint64_id("111"), "111")
        self.assertEqual(positive_uint64_id("00111"), "111")
        self.assertEqual(positive_uint64_id(" 42 "), "42")
        self.assertEqual(
            positive_uint64_id(str((1 << 64) - 1)), str((1 << 64) - 1)
        )

    def test_rejects(self):
        for bad in (
            True, False, 0, -1, "0", "000", "", "  ", None, 1.5, 111.0,
            "12x", "1.5", "+12", "-12", "1_000", b"111", str(1 << 64),
            (1 << 64), "١٢٣", [111], {"id": 111},
        ):
            self.assertIsNone(positive_uint64_id(bad), repr(bad))


class TestBuildSelectionSnapshot(unittest.TestCase):
    def test_partial_sources_union_overrides_wins(self):
        snap = build_selection_snapshot(
            {"manifests": {10: 111}},
            {"_live_gids": {"11": "222"}},
            {"manifest_overrides": {10: 333}},
        )
        self.assertEqual(snap["targets"], {"10": "333", "11": "222"})
        self.assertEqual(
            set(snap), {"branch", "build_id", "targets", "require_proxy", "pinned"}
        )
        self.assertEqual(snap["branch"], "public")
        self.assertIsNone(snap["build_id"])
        self.assertFalse(snap["pinned"])
        self.assertFalse(snap["require_proxy"])

    def test_global_field_priority_beats_carrier_order(self):
        # manifest_overrides in the LOW carrier still beats manifests
        # in the HIGH carrier: field priority is global, not per-carrier.
        snap = build_selection_snapshot(
            {"manifest_overrides": {"10": "111"}},
            {"manifests": {"10": "999"}},
        )
        self.assertEqual(snap["targets"], {"10": "111"})

    def test_other_branch_sources_excluded(self):
        snap = build_selection_snapshot(
            {"branch": "beta", "manifests": {"10": "111"}},
            {"branch": "public", "manifests": {"10": "999", "11": "555"}},
        )
        self.assertEqual(snap["branch"], "public")
        self.assertEqual(snap["targets"], {"10": "999", "11": "555"})

    def test_metadata_only_branch_and_build_preserved(self):
        snap = build_selection_snapshot(
            {"manifests": {"10": "111"}},
            {"branch": "beta", "buildid": "202"},
        )
        self.assertEqual(snap["branch"], "beta")
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "111"})

    def test_explicit_other_branch_targets_do_not_contaminate(self):
        snap = build_selection_snapshot(
            {"branch": "public", "manifests": {"10": "111"}, "buildid": "101"},
            {"branch": "beta", "buildid": "202"},
        )
        self.assertEqual(snap["branch"], "beta")
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {})

    def test_explicit_unknown_build_never_falls_back(self):
        for unknown in ("unknown", "", None, "bogus", 0):
            snap = build_selection_snapshot(
                {"buildid": "101"}, {"buildid": unknown}
            )
            self.assertIsNone(snap["build_id"], repr(unknown))

    def test_highest_known_build_wins(self):
        snap = build_selection_snapshot({"buildid": "101"}, {"buildid": "202"})
        self.assertEqual(snap["build_id"], "202")

    def test_foreign_build_carrier_excluded_from_targets(self):
        # Old 101 game data must not contaminate chosen 202 metadata.
        snap = build_selection_snapshot(
            {"buildid": "101", "manifests": {"10": "111", "11": "222"}},
            {"buildid": "202", "manifest_overrides": {"10": "888"}},
        )
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "888"})

    def test_same_build_partial_sources_union_preserved(self):
        snap = build_selection_snapshot(
            {"buildid": "202", "manifests": {"10": "111"}},
            {"buildid": "202", "_live_gids": {"11": "222"}},
            {"manifest_overrides": {"10": "333"}},
        )
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "333", "11": "222"})

    def test_no_build_field_carrier_remains_partial_compatible(self):
        snap = build_selection_snapshot(
            {"manifests": {"11": "222"}},
            {"buildid": "202", "manifest_overrides": {"10": "888"}},
        )
        self.assertEqual(snap["targets"], {"10": "888", "11": "222"})

    def test_explicit_unknown_build_source_cannot_launder(self):
        # Explicit-unknown carrier vs chosen known 202: excluded.
        snap = build_selection_snapshot(
            {"buildid": "unknown", "manifests": {"11": "222"}},
            {"buildid": "202", "manifest_overrides": {"10": "888"}},
        )
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "888"})
        # Highest explicit unknown wins the build (None); known-build
        # foreign carriers are excluded, unknown carrier's own targets
        # stay under the unknown build.
        snap = build_selection_snapshot(
            {"buildid": "101", "manifests": {"10": "111"}},
            {"buildid": None, "manifests": {"12": "999"}},
        )
        self.assertIsNone(snap["build_id"])
        self.assertEqual(snap["targets"], {"12": "999"})

    def test_pinned_build_id_only_when_source_pinned(self):
        stale = build_selection_snapshot(
            {"buildid": "101"}, {"pinned_build_id": "202"}
        )
        self.assertEqual(stale["build_id"], "101")
        pinned = build_selection_snapshot(
            {"buildid": "101"},
            {"pin_build": True, "pinned_build_id": "202"},
        )
        self.assertEqual(pinned["build_id"], "202")
        self.assertTrue(pinned["pinned"])

    def test_explicit_false_pin_overrides_older_true(self):
        snap = build_selection_snapshot(
            {"pin_build": True, "pinned_build_id": "202"},
            {"pin_build": False, "buildid": "303"},
        )
        self.assertFalse(snap["pinned"])
        self.assertEqual(snap["build_id"], "303")

    def test_canonical_pin_beats_legacy_internal(self):
        # omega_resume._intent_pin_value precedence: canonical
        # pin_build (present, not None) wins over legacy _pin_build.
        snap = build_selection_snapshot(
            {"pin_build": False, "_pin_build": True,
             "pinned_build_id": "202", "buildid": "303"}
        )
        self.assertFalse(snap["pinned"])
        self.assertEqual(snap["build_id"], "303")

    def test_canonical_true_internal_none_is_pinned(self):
        snap = build_selection_snapshot(
            {"pin_build": True, "_pin_build": None, "pinned_build_id": "202"}
        )
        self.assertTrue(snap["pinned"])
        self.assertEqual(snap["build_id"], "202")

    def test_canonical_none_falls_back_to_internal(self):
        snap = build_selection_snapshot(
            {"pin_build": None, "_pin_build": True, "pinned_build_id": "202"}
        )
        self.assertTrue(snap["pinned"])
        self.assertEqual(snap["build_id"], "202")

    def test_both_pin_none_is_not_explicit(self):
        snap = build_selection_snapshot({"pin_build": None, "_pin_build": None})
        self.assertFalse(snap["pinned"])
        # No explicit pin from the high carrier: older known pin stands.
        snap = build_selection_snapshot(
            {"pin_build": True, "pinned_build_id": "202"},
            {"pin_build": None, "_pin_build": None},
        )
        self.assertTrue(snap["pinned"])
        self.assertEqual(snap["build_id"], "202")

    def test_require_proxy_or_across_all_carriers_and_branches(self):
        snap = build_selection_snapshot(
            {"_require_proxy": True, "branch": "beta"},
            {"branch": "public", "require_proxy": False},
        )
        self.assertTrue(snap["require_proxy"])
        snap2 = build_selection_snapshot(
            {"require_proxy": False}, {"_require_proxy": True}
        )
        self.assertTrue(snap2["require_proxy"])

    def test_blank_gid_entries_skipped(self):
        snap = build_selection_snapshot(
            {"manifests": {"10": None, "11": " ", "12": "222"}}
        )
        self.assertEqual(snap["targets"], {"12": "222"})

    def test_malformed_gid_raises_without_exposing_value(self):
        with self.assertRaises(ValueError) as ctx:
            build_selection_snapshot({"manifests": {"10": SECRET_URL}})
        message = str(ctx.exception)
        self.assertNotIn("s3cret", message)
        self.assertNotIn("alice", message)
        self.assertNotIn("127.0.0.1", message)
        self.assertNotIn(SECRET_URL, message)

    def test_accepted_record_outranks_reparse(self):
        # Exact reparse case: accepted 202/{10:888} (required) on the
        # meta job; a later parser overwrites top-level fields with
        # public/303 and adds foreign depot 11. The stored record must
        # keep the snapshot at accepted 202 / {10: 888}.
        meta = apply_accepted_selection(
            {"branch": "public", "buildid": "101",
             "manifests": {"10": "111", "11": "222"}},
            _selection(branch="public", build_id="202",
                       targets={"10": "888"}, require_proxy=True),
        )
        parsed = {
            "branch": "public", "buildid": "303",
            "manifests": {"10": "888", "11": "999"},
            "manifest_overrides": {"11": "999"},
        }
        snap = build_selection_snapshot(meta, parsed)
        self.assertEqual(snap["branch"], "public")
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "888"})
        self.assertTrue(snap["require_proxy"])

    def test_accepted_record_same_identity_extras_allowed(self):
        meta = apply_accepted_selection(
            {"branch": "public", "buildid": "101"},
            _selection(branch="public", build_id="202",
                       targets={"10": "888"}, require_proxy=True),
        )
        parsed202 = {"branch": "public", "buildid": "202",
                     "manifests": {"10": "888", "11": "999"}}
        snap = build_selection_snapshot(meta, parsed202)
        self.assertEqual(snap["build_id"], "202")
        self.assertEqual(snap["targets"], {"10": "888", "11": "999"})

    def test_newer_accepted_record_wins(self):
        first = apply_accepted_selection(
            {"branch": "public", "buildid": "101"},
            _selection(build_id="202", targets={"10": "888"},
                       require_proxy=True),
        )
        second = apply_accepted_selection(
            {"branch": "public", "buildid": "202"},
            _selection(build_id="404", targets={"10": "777"}),
        )
        snap = build_selection_snapshot(first, second)
        self.assertEqual(snap["build_id"], "404")
        self.assertEqual(snap["targets"], {"10": "777"})
        # Never-weaken: the first record required the route.
        self.assertTrue(snap["require_proxy"])

    def test_corrupted_accepted_record_raises_credential_safe(self):
        bad_records = [
            SECRET_URL,
            {"branch": "public"},
            {"branch": "public", "build_id": "202",
             "targets": {"10": SECRET_URL},
             "require_proxy": False, "pinned": False},
            {"branch": "public", "build_id": None, "targets": {},
             "require_proxy": False, "pinned": True},
        ]
        for record in bad_records:
            carrier = {
                "branch": "public", "buildid": "101",
                "manifests": {"10": "111"},
                "_accepted_selection": record,
            }
            with self.assertRaises(ValueError) as ctx:
                build_selection_snapshot(carrier)
            self.assertNotIn("s3cret", str(ctx.exception), repr(record)[:60])
            self.assertNotIn("alice", str(ctx.exception), repr(record)[:60])

    def test_non_mapping_carriers_ignored(self):
        snap = build_selection_snapshot(None, "junk", {"buildid": "101"})
        self.assertEqual(snap["build_id"], "101")
        self.assertEqual(snap["branch"], "public")


class TestFreezeAcceptedSelection(unittest.TestCase):
    def test_validates_and_copies_targets(self):
        targets = {"10": 111, "11": "222"}
        frozen = freeze_accepted_selection(
            branch=" beta ", targets=targets, build_id=202,
            pinned=False, require_proxy=False,
        )
        self.assertEqual(frozen["branch"], "beta")
        self.assertEqual(frozen["build_id"], "202")
        self.assertEqual(frozen["targets"], {"10": "111", "11": "222"})
        targets["10"] = "999"
        self.assertEqual(frozen["targets"]["10"], "111")

    def test_blank_branch_defaults_public(self):
        frozen = freeze_accepted_selection(
            branch="", targets={}, build_id=None,
            pinned=False, require_proxy=False,
        )
        self.assertEqual(frozen["branch"], "public")
        self.assertIsNone(frozen["build_id"])

    def test_required_unknown_build_refused(self):
        with self.assertRaises(ValueError):
            freeze_accepted_selection(
                branch="public", targets={"10": "111"}, build_id=None,
                pinned=False, require_proxy=True,
            )

    def test_required_unknown_build_empty_targets_allowed(self):
        # Local entitlement-only config, no download: unknown content
        # identity must not disable it. Pinned+unknown still refuses.
        frozen = freeze_accepted_selection(
            branch="public", targets={}, build_id=None,
            pinned=False, require_proxy=True,
        )
        self.assertIsNone(frozen["build_id"])
        self.assertTrue(frozen["require_proxy"])
        with self.assertRaises(ValueError):
            freeze_accepted_selection(
                branch="public", targets={}, build_id=None,
                pinned=True, require_proxy=True,
            )

    def test_pinned_unknown_build_always_refused(self):
        with self.assertRaises(ValueError):
            freeze_accepted_selection(
                branch="public", targets={"10": "111"}, build_id="unknown",
                pinned=True, require_proxy=False,
            )

    def test_unflagged_unknown_build_allowed_without_inventing(self):
        frozen = freeze_accepted_selection(
            branch="public", targets={"10": "111"}, build_id=None,
            pinned=False, require_proxy=False,
        )
        self.assertIsNone(frozen["build_id"])

    def test_invalid_targets_raise_credential_safe(self):
        for bad_targets in ({"10": SECRET_URL}, {"10": None}, {0: "111"}, None, "x"):
            with self.assertRaises(ValueError) as ctx:
                freeze_accepted_selection(
                    branch="public", targets=bad_targets, build_id="1",
                    pinned=False, require_proxy=False,
                )
            self.assertNotIn("s3cret", str(ctx.exception), repr(bad_targets))


class TestApplyAcceptedSelection(unittest.TestCase):
    def test_unpinned_known_build_always_stamped_and_clears_stale_pin(self):
        job = {
            "branch": "public", "buildid": "101",
            "pin_build": True, "_pin_build": True, "pinned_build_id": "101",
            "manifests": {"10": "999", "12": "555"},
            "_require_proxy": True,
        }
        result = apply_accepted_selection(job, _selection())
        self.assertEqual(result["buildid"], "303")
        self.assertFalse(result["pin_build"])
        self.assertFalse(result["_pin_build"])
        self.assertNotIn("pinned_build_id", result)
        # Required route never weakened by an unflagged snapshot.
        self.assertTrue(result["_require_proxy"])
        self.assertTrue(result["require_proxy"])
        # Exact accepted maps. This job is proxy-required (_require_proxy
        # in the job) and its build changes 101 -> 303, so unselected
        # depot 12's foreign-build GID must NOT be preserved/relabeled.
        self.assertEqual(result["manifest_overrides"], {"10": "333"})
        self.assertEqual(result["_live_gids"], {"10": "333"})
        self.assertEqual(result["manifests"], {"10": "333"})
        self.assertEqual(result["branch"], "public")
        # Input untouched.
        self.assertEqual(job["buildid"], "101")
        self.assertEqual(job["manifests"], {"10": "999", "12": "555"})

    def test_unpin_preserves_independent_rollback_markers(self):
        job = {
            "buildid": "202", "pin_build": True, "_pin_build": True,
            "pinned_build_id": "202", "is_rollback": True, "_is_rollback": True,
        }
        result = apply_accepted_selection(job, _selection(build_id="303"))
        self.assertEqual(result["buildid"], "303")
        self.assertFalse(result["pin_build"])
        self.assertNotIn("pinned_build_id", result)
        self.assertTrue(result["is_rollback"])
        self.assertTrue(result["_is_rollback"])

    def test_pinned_apply_stamps_pin_and_rollback(self):
        result = apply_accepted_selection(
            {"buildid": "101"},
            _selection(build_id="202", pinned=True, branch="beta"),
        )
        self.assertEqual(result["branch"], "beta")
        self.assertEqual(result["buildid"], "202")
        self.assertEqual(result["pinned_build_id"], "202")
        self.assertTrue(result["pin_build"])
        self.assertTrue(result["_pin_build"])
        self.assertTrue(result["is_rollback"])
        self.assertTrue(result["_is_rollback"])

    def test_required_selection_flag_propagates(self):
        result = apply_accepted_selection(
            {}, _selection(require_proxy=True)
        )
        self.assertTrue(result["_require_proxy"])
        self.assertTrue(result["require_proxy"])

    def test_required_unknown_build_refused(self):
        with self.assertRaises(ValueError):
            apply_accepted_selection(
                {}, _selection(build_id=None, require_proxy=True)
            )
        with self.assertRaises(ValueError):
            apply_accepted_selection(
                {}, _selection(build_id=None, pinned=True)
            )
        # Empty-target entitlement-only required selection applies.
        result = apply_accepted_selection(
            {}, _selection(build_id=None, targets={}, require_proxy=True)
        )
        self.assertTrue(result["_require_proxy"])
        self.assertNotIn("buildid", result)

    def test_job_required_flag_guards_unknown_build_before_freeze(self):
        # Exact bypass case: job requires proxy, snapshot does not,
        # build unknown, targets non-empty. Effective OR must feed
        # the freeze guard, not be applied after validation.
        for job_field in ("_require_proxy", "require_proxy"):
            job = {job_field: True, "buildid": "101"}
            with self.assertRaises(ValueError) as ctx:
                apply_accepted_selection(
                    job,
                    _selection(build_id=None, targets={"10": "111"},
                               require_proxy=False, pinned=False),
                )
            self.assertNotIn("101", str(ctx.exception))
        # Empty-target entitlement-only variant still applies.
        result = apply_accepted_selection(
            {"_require_proxy": True, "buildid": "101"},
            _selection(build_id=None, targets={}, require_proxy=False),
        )
        self.assertTrue(result["_require_proxy"])
        self.assertEqual(result["buildid"], "101")

    def test_unflagged_unknown_build_invents_nothing(self):
        result = apply_accepted_selection(
            {"buildid": "101"},
            _selection(build_id=None, pinned=False, require_proxy=False),
        )
        self.assertEqual(result["buildid"], "101")  # untouched, not invented
        self.assertFalse(result["pin_build"])

    def test_output_target_maps_are_independent_copies(self):
        job = {"manifests": {"10": "999"}}
        sel = _selection()
        result = apply_accepted_selection(job, sel)
        result["manifests"]["10"] = "777"
        result["manifest_overrides"]["10"] = "777"
        result["_live_gids"]["10"] = "777"
        self.assertEqual(job["manifests"], {"10": "999"})
        self.assertEqual(sel["targets"], {"10": "333"})

    def test_apply_rebuild_does_not_launder_foreign_gid(self):
        # Exact laundering case: required job, build 101 -> 202, only
        # depot 10 accepted. Depot 11's old GID must not survive under
        # build 202, and rebuilding a snapshot from the result must
        # claim ONLY the accepted target.
        job = {
            "branch": "public", "buildid": "101",
            "manifests": {"10": "111", "11": "222"},
            "_require_proxy": True,
        }
        result = apply_accepted_selection(
            job,
            _selection(branch="public", build_id="202",
                       targets={"10": "888"}, require_proxy=True),
        )
        self.assertEqual(result["manifests"], {"10": "888"})
        rebuilt = build_selection_snapshot(result)
        self.assertEqual(rebuilt["branch"], "public")
        self.assertEqual(rebuilt["build_id"], "202")
        self.assertEqual(rebuilt["targets"], {"10": "888"})

    def test_apply_same_identity_preserves_unselected(self):
        # Required job, branch+build identity unchanged: unselected
        # existing GIDs belong to the accepted build and are kept.
        job = {
            "branch": "public", "buildid": "202",
            "manifests": {"10": "111", "11": "222"},
            "_require_proxy": True,
        }
        result = apply_accepted_selection(
            job,
            _selection(branch="public", build_id="202",
                       targets={"10": "888"}, require_proxy=False),
        )
        self.assertEqual(result["manifests"], {"11": "222", "10": "888"})
        rebuilt = build_selection_snapshot(result)
        self.assertEqual(rebuilt["targets"], {"11": "222", "10": "888"})

    def test_apply_branch_change_required_exact_manifests(self):
        job = {
            "branch": "public", "buildid": "202",
            "manifests": {"10": "111", "11": "222"},
            "_require_proxy": True,
        }
        result = apply_accepted_selection(
            job,
            _selection(branch="beta", build_id="202",
                       targets={"10": "888"}, require_proxy=True),
        )
        self.assertEqual(result["manifests"], {"10": "888"})
        self.assertEqual(result["branch"], "beta")

    def test_apply_unknown_original_identity_required_exact(self):
        # No branch/build on the job: identity cannot be proven, so a
        # required file job gets exactly the accepted manifests.
        job = {
            "manifests": {"10": "111", "11": "222"},
            "_require_proxy": True,
        }
        result = apply_accepted_selection(
            job,
            _selection(build_id="202", targets={"10": "888"},
                       require_proxy=True),
        )
        self.assertEqual(result["manifests"], {"10": "888"})

    def test_non_dict_or_incomplete_selection_raises_fixed_error(self):
        for bad in (SECRET_URL, None, 42, ["branch"], {"branch": "public"}):
            with self.assertRaises(ValueError) as ctx:
                apply_accepted_selection({}, bad)
            self.assertNotIn("s3cret", str(ctx.exception), repr(bad))
        with self.assertRaises(ValueError):
            apply_accepted_selection("not-a-dict", _selection())

    def test_apply_stores_record_and_exact_selected_scope(self):
        job = {"selected_depots_list": ["999"], "manifests": {"10": "999"}}
        sel = _selection()
        result = apply_accepted_selection(job, sel)
        # Stale parser scope is replaced by exactly the accepted IDs.
        self.assertEqual(result["selected_depots_list"], ["10"])
        self.assertEqual(
            result["_accepted_selection"],
            {"branch": "public", "build_id": "303",
             "targets": {"10": "333"},
             "require_proxy": False, "pinned": False},
        )
        # Copy isolation: mutating the selection or the result's
        # manifests cannot rewrite the stored record.
        sel["targets"]["10"] = "777"
        result["manifests"]["10"] = "777"
        self.assertEqual(result["_accepted_selection"]["targets"], {"10": "333"})
        # JSON round-trip: the record persists and rebuilds identically.
        restored = json.loads(json.dumps(result))
        snap = build_selection_snapshot(restored)
        self.assertEqual(snap["build_id"], "303")
        self.assertEqual(snap["targets"], {"10": "333"})

    def test_snapshot_roundtrip(self):
        snap = build_selection_snapshot(
            {"branch": "beta", "manifests": {"10": "111"}, "buildid": "202"}
        )
        result = apply_accepted_selection(
            {"manifests": {"10": "999", "11": "555"}}, snap
        )
        self.assertEqual(result["branch"], "beta")
        self.assertEqual(result["buildid"], "202")
        self.assertEqual(result["manifest_overrides"], {"10": "111"})
        self.assertEqual(result["manifests"], {"11": "555", "10": "111"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
