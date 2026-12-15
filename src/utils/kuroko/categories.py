"""Stealth masking-scope categories.

A category toggle means "mask this destination while the Stealth master
switch (``enable_stealth_proxy``) is ON":

* CDN masked -> required fetches/downloads route through Stealth and fail
  closed (the existing required-route machinery).
* LIVE_API / THIRD_PARTY masked -> the UI work for that destination is
  skipped silently (threads never start); local/cached tiers still run.
* Category OFF (or master OFF) -> nothing is masked; legacy direct
  behaviour applies exactly as for an unflagged job.

Defaults live here and in the Stealth settings tab (which mirrors them);
both must agree. Reading a category is a pure settings lookup: no lease
acquisition and no network.
"""

from enum import Enum


class Category(str, Enum):
    CDN = "cdn"
    LIVE_API = "live_api"
    THIRD_PARTY = "third_party"


# category -> (settings key, default when the key is absent)
CATEGORY_SETTINGS = {
    Category.CDN: ("stealth_mask_cdn", True),
    Category.LIVE_API: ("stealth_mask_live_api", False),
    Category.THIRD_PARTY: ("stealth_mask_third_party", False),
}

# Flat view for callers/tests that want the defaults by category value.
DEFAULTS = {category.value: default for category, (_key, default) in CATEGORY_SETTINGS.items()}

_MASTER_KEY = "enable_stealth_proxy"


def _resolve_settings(settings):
    if settings is not None:
        return settings
    from utils.settings import get_settings

    return get_settings()


def _bool_setting(settings, key, default):
    try:
        raw = settings.value(key, default, type=bool)
    except TypeError:
        raw = settings.value(key, default)
    except Exception:
        return default
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes")
    return bool(raw)


def _category_of(category):
    if isinstance(category, Category):
        return category
    return Category(str(category).strip().lower())


def is_category_masked(category, *, settings=None) -> bool:
    """True when ``category`` is masked under the current settings.

    Master OFF masks nothing. ``settings=None`` reads the application
    settings. Invalid category values fall back to unmasked rather than
    raising into UI guards.
    """
    try:
        cat = _category_of(category)
    except Exception:
        return False
    resolved = _resolve_settings(settings)
    if resolved is None:
        return False
    if not _bool_setting(resolved, _MASTER_KEY, False):
        return False
    key, default = CATEGORY_SETTINGS[cat]
    return _bool_setting(resolved, key, default)


def cdn_requires_route(*, settings=None) -> bool:
    """True when CDN fetches must route through Stealth (fail closed).

    This is the dispatch computation: master ON and the CDN mask ON.
    """
    return is_category_masked(Category.CDN, settings=settings)
