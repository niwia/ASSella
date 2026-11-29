'''Single owner for the installed build-id record.

ASSella stores one fact in two shapes:

    installed_buildid/<appid>/<branch>   preferred, branch-scoped
    installed_buildid/<appid>            legacy flat key, kept for compat

Reading, stamping and clearing those keys is spread across the UI, managers
and tasks. This module owns the key shapes, the numeric validation and the
read precedence, so callers never compose a key by hand.

Precedence is explicit at the call site: ``resolve_installed_build`` takes
``prefer='settings'`` (verified stamp first) or ``prefer='acf'`` (Steam
on-disk build first). No disk access happens at import time.
'''

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_INVALID_APPIDS = frozenset({'', '0', 'n/a', 'unknown'})
_BUILDID_RE = re.compile(r'buildid\D+(\d+)')

logger = logging.getLogger(__name__)


def _normalize_appid(appid: Any) -> str:
    text = str(appid or '').strip()
    return '' if text.lower() in _INVALID_APPIDS else text


def is_valid_build_id(value: Any) -> bool:
    '''A build id is a positive integer written as digits.'''
    text = str(value or '').strip()
    return text.isdigit() and text != '0'


def _clean_build_id(value: Any) -> str:
    text = str(value or '').strip()
    return text if is_valid_build_id(text) else ''


def _get_settings(settings: Any = None) -> Any:
    if settings is not None:
        return settings
    from utils.settings import get_settings

    return get_settings()


def build_key(appid: Any, branch: Optional[str] = None) -> str:
    '''QSettings key for the build id, branch-scoped when a branch is given.'''
    aid = _normalize_appid(appid)
    if not aid:
        raise ValueError('installed build id requires a valid appid')
    branch_text = str(branch or '').strip()
    if branch_text:
        return f'installed_buildid/{aid}/{branch_text}'
    return f'installed_buildid/{aid}'


def _read_setting(settings: Any, key: str) -> str:
    try:
        return _clean_build_id(settings.value(key, '', type=str))
    except Exception:
        return ''


def installed_branch(appid: Any, settings: Any = None) -> str:
    '''Branch the game is currently installed on, as ASSella recorded it.'''
    aid = _normalize_appid(appid)
    if not aid:
        return ''
    try:
        store = _get_settings(settings)
        return str(store.value(f'installed_branch/{aid}', '', type=str) or '').strip()
    except Exception:
        return ''


def read_installed_build(
    appid: Any,
    branch: Optional[str] = None,
    settings: Any = None,
    *,
    use_installed_branch: bool = True,
) -> str:
    '''Read the stamped build id, branch-scoped key first, then the flat key.'''
    aid = _normalize_appid(appid)
    if not aid:
        return ''
    store = _get_settings(settings)
    branch_text = str(branch or '').strip()
    if not branch_text and use_installed_branch:
        branch_text = installed_branch(aid, store)
    if branch_text:
        found = _read_setting(store, build_key(aid, branch_text))
        if found:
            return found
    return _read_setting(store, build_key(aid))


def find_appmanifest(appid: Any, game_data: Optional[dict] = None) -> Optional[str]:
    '''Locate the Steam appmanifest for ``appid`` using the shared lookup.'''
    aid = _normalize_appid(appid)
    if not aid:
        return None
    try:
        from utils.steam_acf import find_appmanifest_path

        path = find_appmanifest_path(game_data or {}, aid)
        return str(path) if path else None
    except Exception as e:
        logger.debug(f'[BuildIdentity] Could not find appmanifest for {aid}: {e}')
        return None


def read_acf_build(appid: Any, game_data: Optional[dict] = None) -> str:
    '''Read the build id Steam registered in the appmanifest, if any.'''
    path = find_appmanifest(appid, game_data)
    if not path:
        return ''
    try:
        content = Path(path).read_text(encoding='utf-8', errors='ignore')
    except Exception:
        return ''
    match = _BUILDID_RE.search(content)
    return _clean_build_id(match.group(1)) if match else ''


@dataclass(frozen=True)
class InstalledBuild:
    '''A resolved build id and the source it came from.'''

    build_id: str
    source: str  # 'branch' | 'flat' | 'acf' | 'game_data' | 'none'

    def __bool__(self) -> bool:
        return bool(self.build_id)


def read_installed_build_origin(
    appid: Any,
    branch: Optional[str] = None,
    settings: Any = None,
    *,
    use_installed_branch: bool = True,
) -> InstalledBuild:
    '''Like :func:`read_installed_build`, but also reports where it came from.'''
    aid = _normalize_appid(appid)
    if not aid:
        return InstalledBuild('', 'none')
    store = _get_settings(settings)
    branch_text = str(branch or '').strip()
    if not branch_text and use_installed_branch:
        branch_text = installed_branch(aid, store)
    if branch_text:
        found = _read_setting(store, build_key(aid, branch_text))
        if found:
            return InstalledBuild(found, 'branch')
    found = _read_setting(store, build_key(aid))
    if found:
        return InstalledBuild(found, 'flat')
    return InstalledBuild('', 'none')


def resolve_installed_build(
    appid: Any,
    game_data: Optional[dict] = None,
    branch: Optional[str] = None,
    *,
    prefer: str = 'settings',
    settings: Any = None,
) -> InstalledBuild:
    '''Resolve the build id with an explicit preference of source.

    ``prefer='settings'`` trusts ASSella's verified stamp before Steam's
    appmanifest; ``prefer='acf'`` trusts Steam's on-disk build first. Both
    fall back to the other source, then to ``game_data['buildid']``.
    '''
    aid = _normalize_appid(appid)
    if not aid:
        return InstalledBuild('', 'none')

    def _from_settings() -> InstalledBuild:
        return read_installed_build_origin(aid, branch=branch, settings=settings)

    def _from_acf() -> InstalledBuild:
        found = read_acf_build(aid, game_data)
        return InstalledBuild(found, 'acf') if found else InstalledBuild('', 'none')

    order = (_from_acf, _from_settings) if prefer == 'acf' else (_from_settings, _from_acf)
    for step in order:
        result = step()
        if result.build_id:
            return result

    fallback = _clean_build_id((game_data or {}).get('buildid'))
    return InstalledBuild(fallback, 'game_data') if fallback else InstalledBuild('', 'none')


def stamp_installed_build(
    appid: Any,
    build_id: Any,
    branch: Optional[str] = None,
    settings: Any = None,
) -> bool:
    '''Write the branch-scoped and legacy flat keys. Returns False if invalid.'''
    aid = _normalize_appid(appid)
    bid = _clean_build_id(build_id)
    if not aid or not bid:
        return False
    store = _get_settings(settings)
    branch_text = str(branch or '').strip()
    if branch_text:
        store.setValue(build_key(aid, branch_text), bid)
    store.setValue(build_key(aid), bid)
    return True


def clear_installed_build(
    appid: Any,
    branch: Optional[str] = None,
    settings: Any = None,
) -> int:
    '''Remove stamped build ids. Returns the number of keys removed.

    With ``branch`` only that branch and the flat key are removed (a stale
    package must not leave a build id behind). Without it, every branch-scoped
    key for the appid is removed as well, which is what uninstall and
    de-integration need.
    '''
    aid = _normalize_appid(appid)
    if not aid:
        return 0
    store = _get_settings(settings)
    removed = 0
    keys = [build_key(aid)]
    if branch is not None and str(branch).strip():
        keys.append(build_key(aid, branch))
    else:
        try:
            prefix = f'installed_buildid/{aid}/'
            keys.extend([k for k in store.allKeys() if str(k).startswith(prefix)])
        except Exception as e:
            logger.debug(f'[BuildIdentity] Could not enumerate build keys for {aid}: {e}')
    for key in dict.fromkeys(keys):
        try:
            if store.contains(key):
                store.remove(key)
                removed += 1
        except Exception as e:
            logger.debug(f'[BuildIdentity] Could not remove {key}: {e}')
            continue
    return removed