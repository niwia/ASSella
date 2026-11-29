#!/usr/bin/env python3
"""Table-driven eligibility for the three AT0-M migration entry points.

No Qt, no network and no real QSettings: the plan reads fake settings and a
fake complication probe. The policy difference between batch and single-game
moves is asserted explicitly.

    python3 scripts/test_atom_migration_plan.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from utils.atom_migration_plan import (
    MigrationPlan,
    MigrationSource,
    SkipReason,
    build_migration_plan,
)


class FakeSettings:
    def __init__(self, **values):
        self.values = dict(values)
        self.reads = []

    def value(self, key, default=None, type=None):  # noqa: A002 - QSettings shape
        self.reads.append(key)
        value = self.values.get(key, default)
        if value is None:
            return default
        if type is bool:
            return bool(value)
        return value

    def setValue(self, key, value):
        raise AssertionError(f"migration plan must not write {key}={value!r}")


class FakeComplicationProbe:
    def __init__(self, payload=None):
        self.payload = payload or {"has_complications": True, "pinned": {"build_id": "7"}}
        self.calls = []

    def __call__(self, game, settings):
        self.calls.append((game, settings))
        return dict(self.payload)


class MigrationPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.install = Path(self.tmp.name) / "game"
        self.install.mkdir()

    def _game(self, appid, **extra):
        game = {
            "appid": str(appid),
            "game_name": f"Game {appid}",
            "is_accela_install": True,
            "install_path": str(self.install),
        }
        game.update(extra)
        return game

    def test_batch_skips_the_strict_guards_with_stable_reasons(self):
        settings = FakeSettings(**{"pin_build/200": True, "dlc_only_mode/300": True})
        games = [
            self._game(100),
            self._game(200),
            self._game(300),
            self._game(400, is_atom=True),
            self._game(500, is_accela_install=False),
            self._game(600, install_path=str(Path(self.tmp.name) / "missing")),
            self._game(700, is_atom=True, acf_pending=True),
            self._game(800, is_rollback=True),
            self._game(900, metadata={"pin_build": True}),
        ]
        probe = FakeComplicationProbe()

        plan = build_migration_plan(
            games, source=MigrationSource.BATCH, settings=settings, complication_probe=probe
        )

        self.assertIsInstance(plan, MigrationPlan)
        self.assertEqual([g["appid"] for g in plan.eligible_games], ["100", "700"])
        reasons = {g["appid"]: reason for g, reason in plan.skipped_games}
        self.assertEqual(reasons["200"], SkipReason.PINNED)
        self.assertEqual(reasons["300"], SkipReason.DLC_ONLY)
        self.assertEqual(reasons["400"], SkipReason.ALREADY_ATOM)
        self.assertEqual(reasons["500"], SkipReason.NOT_ACCELLA)
        self.assertEqual(reasons["600"], SkipReason.NOT_INSTALLED)
        self.assertEqual(reasons["800"], SkipReason.PINNED)
        self.assertEqual(reasons["900"], SkipReason.PINNED)
        self.assertEqual(probe.calls, [])
        self.assertFalse(plan.complications)

    def test_batch_preserves_the_original_record_and_resolves_library_path(self):
        library = Path(self.tmp.name) / "library"
        install = library / "steamapps" / "common" / "Folder Name"
        install.mkdir(parents=True)
        game = {
            "appid": "42",
            "game_name": "Folder Game",
            "is_accela_install": True,
            "library_path": str(library),
            "installdir": "Folder Name",
        }

        plan = build_migration_plan(
            [game], source=MigrationSource.BATCH, settings=FakeSettings()
        )

        self.assertEqual(len(plan.eligible_games), 1)
        self.assertEqual(plan.eligible_games[0]["install_path"], str(install))
        self.assertNotIn("install_path", game)

    def test_single_game_allows_dlc_only_and_pinned_but_returns_complications(self):
        settings = FakeSettings(**{"dlc_only_mode/100": True, "pin_build/100": True})
        game = {
            "appid": "100",
            "game_name": "Pinned DLC Only",
            "is_dlc_only": True,
            "_pin_build": True,
            "is_accela_install": False,
        }
        probe = FakeComplicationProbe()

        plan = build_migration_plan(
            [game],
            source=MigrationSource.GAME_DETAILS,
            settings=settings,
            complication_probe=probe,
        )

        self.assertEqual([g["appid"] for g in plan.eligible_games], ["100"])
        self.assertEqual(plan.skipped_games, [])
        self.assertEqual(len(probe.calls), 1)
        self.assertIs(probe.calls[0][1], settings)
        self.assertTrue(plan.complications_for("100")["has_complications"])
        self.assertEqual(plan.complications_for(game)["pinned"]["build_id"], "7")
        self.assertEqual(plan.complications_for("999"), {})

    def test_single_game_still_skips_an_atom_game_before_probing(self):
        probe = FakeComplicationProbe()
        plan = build_migration_plan(
            [self._game(100, is_vapor=True), self._game("unknown")],
            source=MigrationSource.GAME_DETAILS,
            settings=FakeSettings(),
            complication_probe=probe,
        )

        reasons = {g.get("appid"): reason for g, reason in plan.skipped_games}
        self.assertEqual(reasons["100"], SkipReason.ALREADY_ATOM)
        self.assertEqual(reasons["unknown"], SkipReason.INVALID_APPID)
        self.assertEqual(probe.calls, [])

    def test_depot_selection_allows_scoped_dlc_without_accella_or_install(self):
        game = {
            "appid": "42",
            "game_name": "DLC Scope",
            "selected_depots": ["43", "44"],
            "depots": {"43": {"name": "DLC A"}},
            "is_dlc_only": True,
            "_pin_build": True,
        }
        settings = FakeSettings(**{"pin_build/42": True})
        probe = FakeComplicationProbe()

        plan = build_migration_plan(
            [game],
            source=MigrationSource.DEPOT_SELECTION,
            settings=settings,
            complication_probe=probe,
        )

        self.assertEqual(probe.calls, [])
        self.assertEqual(plan.complications, {})
        self.assertEqual(len(plan.eligible_games), 1)
        planned = plan.eligible_games[0]
        self.assertEqual(planned["selected_depots"], ["43", "44"])
        self.assertEqual(planned["depots"], {"43": {"name": "DLC A"}})
        self.assertTrue(planned["is_dlc_only"])

    def test_unknown_source_is_rejected(self):
        with self.assertRaises(ValueError):
            build_migration_plan([], source="not-a-source", settings=FakeSettings())

    def test_non_dict_entries_are_ignored(self):
        plan = build_migration_plan(
            [None, "100", self._game(101)],
            source=MigrationSource.BATCH,
            settings=FakeSettings(),
        )
        self.assertEqual([g["appid"] for g in plan.eligible_games], ["101"])
        self.assertEqual(plan.skipped_games, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
