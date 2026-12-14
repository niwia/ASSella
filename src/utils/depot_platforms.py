"""Which operating systems a depot is for, with no Qt in the room.

Steam records a depot's platforms in its ``oslist`` (``"windows"``,
``"windows,linux"``, ``"macosx"``, ...). When that field is silent, the
description and name are the fallback - ``[Windows]`` tags, combined tags
like ``[Windows][Linux]``, a ``.exe`` hint - and a depot that names no
platform anywhere is *shared*: it belongs to every platform.

``platforms_for_depot`` returns the canonical lowercase names
``windows`` / ``linux`` / ``macos`` / ``android`` in that fixed order.
The ``macosx`` spelling (and other aliases) normalise to ``macos``. An
oslist that names only platforms outside that set (``"ios"``) returns
``()``: named, but none of the four this dialog knows. That is the one
case that is genuinely not shared.

Steam Deck support is kept separate from the platform tuple: a depot
flagged ``steamdeck`` (in its config or its tags) is Deck-marked, and
when no other platform is named that flag alone means Linux (SteamOS).
When an oslist *is* present it stays authoritative - a Windows depot
flagged for Deck still reports Windows, because Deck runs it via Proton.
"""

import re
import typing

__all__ = [
    "ALL_PLATFORMS",
    "PLATFORMS",
    "normalize_platform",
    "platforms_for_depot",
    "depot_matches_platform",
    "is_shared_depot",
    "is_steamdeck_depot",
]

PLATFORMS = ("windows", "linux", "macos", "android")
ALL_PLATFORMS = PLATFORMS

_ALIASES = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "win64": "windows",
    "linux": "linux",
    "linux32": "linux",
    "linux64": "linux",
    "macos": "macos",
    "macosx": "macos",
    "mac": "macos",
    "osx": "macos",
    "apple": "macos",
    "darwin": "macos",
    "android": "android",
}

# oslist values that mean "every platform" rather than a named subset.
_ALL_WORDS = {"all", "multi", "shared", "common", "crossplatform", "cross-platform"}

_DECK_WORDS = {"deck", "steamdeck", "steam_deck", "steam-deck"}

_TOKEN_RE = re.compile(r"[a-z0-9_+-]+")


def normalize_platform(platform) -> str:
    """Canonical platform name for any alias spelling, or ``""`` if unknown."""
    if not isinstance(platform, str):
        return ""
    return _ALIASES.get(platform.strip().lower(), "")


def _tokens(text: str) -> typing.List[str]:
    # Split "+" too, so combined tags like "[Windows+Linux]" yield both names.
    return [
        part
        for tok in _TOKEN_RE.findall(str(text or "").lower())
        for part in tok.split("+")
        if part
    ]


def _platforms_from_tokens(tokens, *, exe_hint: bool = False) -> typing.Set[str]:
    found = set()
    for tok in tokens:
        plat = _ALIASES.get(tok)
        if plat:
            found.add(plat)
    if exe_hint:
        found.add("windows")
    return found


def _ordered(found) -> typing.Tuple[str, ...]:
    return tuple(p for p in PLATFORMS if p in found)


def _config_of(data: dict) -> dict:
    cfg = data.get("config")
    return cfg if isinstance(cfg, dict) else {}


def _oslist_text(data: dict) -> typing.Tuple[str, bool]:
    """(oslist text, present) from the flat/config ``oslist``, else ``os``."""
    raw = data.get("oslist")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = _config_of(data).get("oslist")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = _config_of(data).get("os")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = data.get("os")
    if raw is None:
        return "", False
    if isinstance(raw, (list, tuple, set)):
        return ",".join(str(v) for v in raw), True
    return str(raw), str(raw).strip() != ""


def is_steamdeck_depot(data) -> bool:
    """Whether a depot record marks the depot for Steam Deck.

    Accepts the boolean/string PICS ``steamdeck`` flag (flat or under
    ``config``) and ``[Deck]`` / ``[SteamDeck]`` / "Steam Deck" tags in
    the oslist, description or name.
    """
    if not isinstance(data, dict):
        return False
    for value in (data.get("steamdeck"), _config_of(data).get("steamdeck")):
        if value is True:
            return True
        if isinstance(value, str) and value.strip().lower() in ("1", "true", "yes"):
            return True
        if isinstance(value, int) and value == 1:
            return True
    text = " ".join(
        str(data.get(k) or "") for k in ("oslist", "desc", "name")
    )
    tokens = set(_tokens(text))
    return bool(tokens & _DECK_WORDS) or "steam deck" in text.lower().replace("-", " ")


def _fallback_platforms(data: dict) -> typing.Tuple[str, ...]:
    """Platforms named by the description/name (tags and ``.exe`` included).

    ``()`` when they name nothing known.
    """
    desc = str(data.get("desc") or "")
    name = str(data.get("name") or "")
    text = f"{desc} {name}"
    found = _platforms_from_tokens(
        _tokens(text), exe_hint=(".exe" in text.lower())
    )
    if found:
        return _ordered(found)
    if is_steamdeck_depot(data):
        return ("linux",)
    return ()


def platforms_for_depot(data) -> typing.Tuple[str, ...]:
    """The platforms a depot is for: a tuple subset of ``PLATFORMS``.

    ``ALL_PLATFORMS`` means shared/unmarked (matches every platform);
    ``()`` means an oslist named only platforms outside the known four
    and the description/name named none either.
    """
    if not isinstance(data, dict):
        return ALL_PLATFORMS

    oslist, present = _oslist_text(data)
    if present:
        tokens = _tokens(oslist)
        if set(tokens) & _ALL_WORDS:
            return ALL_PLATFORMS
        found = _platforms_from_tokens(tokens)
        if found:
            return _ordered(found)
        if set(tokens) & _DECK_WORDS:
            # Deck-only marker: SteamOS is Linux.
            return ("linux",)
        # Present but unrecognised (e.g. "x"): the description/name may
        # still name a platform, and that wins over reporting unknown.
        fallback = _fallback_platforms(data)
        if fallback:
            return fallback
        return ()  # named, but no platform this dialog knows

    # oslist silent: fall back to the description/name (tags included).
    return _fallback_platforms(data) or ALL_PLATFORMS  # unmarked: shared


def depot_matches_platform(data, platform: str) -> bool:
    """Whether a depot may be installed for ``platform`` (shared matches all)."""
    plat = normalize_platform(platform)
    if not plat:
        return False
    plats = platforms_for_depot(data)
    return plats == ALL_PLATFORMS or plat in plats


def is_shared_depot(data) -> bool:
    """Whether a depot is unmarked/multi-platform, i.e. for every platform."""
    return platforms_for_depot(data) == ALL_PLATFORMS
