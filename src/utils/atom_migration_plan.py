"""Eligibility plan for moving an ASSella install to AT0-M.

Three entry points ask the same question with deliberately different policy:

* a batch move cannot pause per game, so it refuses DLC-only and pinned games;
* the single-game path can show the complications preflight, so it allows both;
* the depot-selection dialog is already scoped to the user's DLC selection, so
  it allows DLC-only records and does not require a local install path.

The differences live in ``_POLICIES`` below instead of in each dialog. Callers
only render the returned plan and execute its eligible games.
"""

import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


class MigrationSource(str, Enum):
    """The UI path asking for the plan; this selects its policy."""

    BATCH = "batch"
    GAME_DETAILS = "game_details"
    DEPOT_SELECTION = "depot_selection"


class SkipReason:
    """Stable, user-facing reasons. Dialogs render these verbatim."""

    ALREADY_ATOM = "Already in AT0-M"
    NOT_ACCELLA = "Not ASSella Install"
    DLC_ONLY = "DLC-Only Mode"
    PINNED = "Pinned Build / Manifest"
    NOT_INSTALLED = "Not Installed Locally"
    INVALID_APPID = "Invalid AppID"


@dataclass(frozen=True)
class _Policy:
    skip_dlc_only: bool
    skip_pinned: bool
    require_accella_install: bool
    require_local_install: bool
    review_complications: bool


_POLICIES = {
    # Batch: no per-game review, so the strict AGENTS.md guards apply.
    MigrationSource.BATCH: _Policy(
        skip_dlc_only=True,
        skip_pinned=True,
        require_accella_install=True,
        require_local_install=True,
        review_complications=False,
    ),
    # Single game: DLC-only and pinned builds are allowed because the caller
    # shows the complications preflight before executing.
    MigrationSource.GAME_DETAILS: _Policy(
        skip_dlc_only=False,
        skip_pinned=False,
        require_accella_install=False,
        require_local_install=False,
        review_complications=True,
    ),
    # Depot selection already carries the chosen DLC scope and may run before
    # an install path exists, so it only validates the AppID and AT0-M state.
    MigrationSource.DEPOT_SELECTION: _Policy(
        skip_dlc_only=False,
        skip_pinned=False,
        require_accella_install=False,
        require_local_install=False,
        review_complications=False,
    ),
}


@dataclass(frozen=True)
class MigrationPlan:
    """What each call site renders: eligible games, skips, and review data."""

    source: MigrationSource
    eligible_games: List[Dict[str, Any]]
    skipped_games: List[Tuple[Dict[str, Any], str]]
    complications: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def complications_for(self, game_or_appid: Any) -> Dict[str, Any]:
        """Return the detected complications for one eligible game."""
        if isinstance(game_or_appid, dict):
            appid = str(game_or_appid.get("appid", "")).strip()
        else:
            appid = str(game_or_appid or "").strip()
        return self.complications.get(appid, {})


ComplicationProbe = Callable[[Dict[str, Any], Any], Dict[str, Any]]

_INVALID_APPIDS = frozenset(("", "0", "N/A", "unknown"))


def build_migration_plan(
    games: Iterable[Dict[str, Any]],
    *,
    source: MigrationSource,
    settings: Any = None,
    complication_probe: Optional[ComplicationProbe] = None,
) -> MigrationPlan:
    """Classify ``games`` for one migration entry point.

    The returned dicts are shallow copies, so install-path discovery does not
    mutate the library records. Policies with ``review_complications`` also get
    each eligible game's complications detected (the preflight review input);
    pass ``complication_probe`` to replace that I/O in tests.
    """
    try:
        source = MigrationSource(source)
    except ValueError as exc:
        raise ValueError(f"unknown migration source: {source!r}") from exc

    policy = _POLICIES[source]
    if settings is None and (
        policy.skip_dlc_only or policy.skip_pinned or policy.review_complications
    ):
        from utils.settings import get_settings

        settings = get_settings()

    eligible: List[Dict[str, Any]] = []
    skipped: List[Tuple[Dict[str, Any], str]] = []

    for raw_game in games:
        if not isinstance(raw_game, dict):
            continue
        game = dict(raw_game)
        appid = str(game.get("appid", "")).strip()

        if appid in _INVALID_APPIDS:
            skipped.append((game, SkipReason.INVALID_APPID))
            continue

        # A deferred ACF adoption is still an AT0-M record, but the migration
        # must be re-runnable once Steam is closed so the ACF can be adopted.
        if _looks_like_atom(game) and not game.get("acf_pending"):
            skipped.append((game, SkipReason.ALREADY_ATOM))
            continue

        if policy.require_accella_install and not game.get("is_accela_install"):
            skipped.append((game, SkipReason.NOT_ACCELLA))
            continue

        if policy.skip_dlc_only and _is_dlc_only(game, appid, settings):
            skipped.append((game, SkipReason.DLC_ONLY))
            continue

        if policy.skip_pinned and _is_pinned(game, appid, settings):
            skipped.append((game, SkipReason.PINNED))
            continue

        # Resolve even when it is not required: the single-game preflight uses
        # the path to detect EOS/Goldberg complications.
        install_path = _resolve_install_path(game)
        if policy.require_local_install and not install_path:
            skipped.append((game, SkipReason.NOT_INSTALLED))
            continue
        if install_path:
            game["install_path"] = install_path

        eligible.append(game)

    complications: Dict[str, Dict[str, Any]] = {}
    if policy.review_complications and eligible:
        probe = complication_probe or _detect_complications
        for game in eligible:
            appid = str(game.get("appid", "")).strip()
            complications[appid] = probe(game, settings) or {}

    return MigrationPlan(
        source=source,
        eligible_games=eligible,
        skipped_games=skipped,
        complications=complications,
    )


def _looks_like_atom(game: Dict[str, Any]) -> bool:
    """Migration eligibility is intentionally keyed on physical signals.

    ``game_modes.is_atom_managed`` cannot be used here because it lets a
    physical ACCELA marker override an AT0-M flag; for a move, any AT0-M
    signal means the game is already there and must not be moved twice.
    """
    source = str(game.get("source") or "").strip().lower()
    status = str(game.get("update_status") or "").strip().lower()
    return bool(
        game.get("is_atom")
        or game.get("is_vapor")
        or game.get("is_plugin_game")
        or source == "at0-m"
        or status in ("at0m", "vapor")
    )


def _is_dlc_only(game: Dict[str, Any], appid: str, settings: Any) -> bool:
    if any(
        game.get(key)
        for key in ("is_dlc_only", "_dlc_only", "_lock_dlc_only", "dlc_only")
    ):
        return True
    from utils.dlc_helpers import is_dlc_only_mode

    return bool(is_dlc_only_mode(appid, settings=settings))


def _is_pinned(game: Dict[str, Any], appid: str, settings: Any) -> bool:
    metadata = game.get("metadata") or {}
    return bool(
        game.get("pin_build")
        or game.get("_pin_build")
        or game.get("is_rollback")
        or (isinstance(metadata, dict) and metadata.get("pin_build"))
        or settings.value(f"pin_build/{appid}", False, type=bool)
    )


def _resolve_install_path(game: Dict[str, Any]) -> str:
    install_path = str(game.get("install_path") or "").strip()
    if install_path and os.path.isdir(install_path):
        return install_path

    folder = str(game.get("installdir") or game.get("game_name") or "").strip()
    library_path = str(game.get("library_path") or "").strip()
    if folder and library_path:
        candidate = Path(library_path) / "steamapps" / "common" / folder
        if candidate.is_dir():
            return str(candidate)
    return ""


def _detect_complications(game: Dict[str, Any], settings: Any) -> Dict[str, Any]:
    from utils.plugin_games import detect_migration_complications

    return detect_migration_complications(game, settings)
