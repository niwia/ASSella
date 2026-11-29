"""Canonical read/write store for per-game depot selections.

QSettings stores ``depot_selection/{appid}`` as a JSON object. Several UI and
manager paths used to encode/decode that object independently; this module is
the single seam for the canonical format while still accepting the legacy
plain-list payload.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from utils.settings import get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DepotSelection:
    """A saved depot selection and the metadata needed to render it."""

    selected: Tuple[str, ...] = ()
    all_available: Tuple[str, ...] = ()
    descriptions: Mapping[str, str] = field(default_factory=dict)


def storage_key(appid: str) -> str:
    return f"depot_selection/{str(appid).strip()}"


def _store(settings=None):
    return settings if settings is not None else get_settings()


def _text_list(values: Optional[Iterable[Any]]) -> List[str]:
    result: List[str] = []
    seen = set()
    for value in values or ():
        if value is None:
            continue
        text = str(value).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def load_depot_selection(appid: str, settings=None) -> DepotSelection:
    """Load the canonical selection, accepting the legacy list payload."""
    try:
        raw = _store(settings).value(storage_key(appid), "", type=str)
        if not raw:
            return DepotSelection()
        data = json.loads(raw)
    except Exception as e:
        logger.debug("[DepotSelection] Could not read selection for %s: %s", appid, e)
        return DepotSelection()

    if isinstance(data, dict):
        selected = _text_list(data.get("selected"))
        all_available = _text_list(data.get("all_available"))
        descriptions = {
            str(key): str(value)
            for key, value in (data.get("descriptions") or {}).items()
            if value is not None
        }
        return DepotSelection(tuple(selected), tuple(all_available), descriptions)

    if isinstance(data, list):
        return DepotSelection(tuple(_text_list(data)))

    return DepotSelection()


def _depot_info(depots: Optional[Mapping[Any, Any]], depot_id: str) -> Dict[str, Any]:
    if not isinstance(depots, Mapping):
        return {}
    info = depots.get(depot_id)
    if info is None and depot_id.isdigit():
        info = depots.get(int(depot_id))
    return info if isinstance(info, dict) else {}


def save_depot_selection(
    appid: str,
    selected: Iterable[Any],
    depots: Optional[Mapping[Any, Any]] = None,
    settings=None,
) -> bool:
    """Persist the canonical selection, deriving availability and descriptions."""
    selected_ids = _text_list(selected)
    all_available = _text_list(depots.keys()) if isinstance(depots, Mapping) else []
    descriptions = {
        depot_id: str(_depot_info(depots, depot_id).get("desc") or "")
        for depot_id in selected_ids
        if _depot_info(depots, depot_id).get("desc")
    }
    payload = {
        "selected": selected_ids,
        "all_available": all_available,
        "descriptions": descriptions,
    }
    try:
        _store(settings).setValue(storage_key(appid), json.dumps(payload))
        return True
    except Exception as e:
        logger.warning("[DepotSelection] Could not save selection for %s: %s", appid, e)
        return False


def clear_depot_selection(appid: str, settings=None) -> None:
    """Remove the saved selection for ``appid``."""
    _store(settings).remove(storage_key(appid))
