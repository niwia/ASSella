"""How the content-grouped view groups depots, with no Qt in the room.

The classic table is the source of truth for ticks, sizes and status; this
module only reads a plain snapshot of each row (``DepotRow``) and answers the
questions the content view asks of it: which content group a depot belongs
to, what it is called and tagged, how groups order and filter, and what the
sizes add up to. Icons are a rendering concern, so they stay out of the model
- the dialog reads a depot's icon from its source row when it paints.

Everything here is plain data in and plain data out, so the grouping rules
(category, status tags, the shared title prefix most DLCs carry) can be
pinned against hand-built rows.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from utils.depot_platforms import ALL_PLATFORMS, platforms_for_depot

CAT_GAME, CAT_DLC, CAT_MUSIC, CAT_EXTRAS = "game", "dlc", "music", "extras"
CAT_ORDER = (CAT_GAME, CAT_DLC, CAT_MUSIC, CAT_EXTRAS)
CAT_HEADERS = {CAT_GAME: "Content", CAT_DLC: "DLC", CAT_MUSIC: "Soundtracks", CAT_EXTRAS: "Extras"}

_MUSIC_RE = re.compile(r"\b(?:soundtrack|o\.?s\.?t\.?|music|score)\b", re.I)
_EXTRAS_RE = re.compile(r"\b(?:art\s*-?\s*book|artbook|digital\s+(?:art|book)|wallpapers?|comic|guide|manual|making\s+of)\b", re.I)
_TAG_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]*\]\s*)+")
# Status prefixes the classic table puts in front of its label. Here they are
# pills, so only these are lifted out; OS / arch / DLC / language tags stay.
_STATUS_PREFIX_RE = re.compile(
    r"^(?:\s*\[(?:Steam Owned|Unreleased|No Key|Key Ready|Awaiting Key|Missing|Checking|Recovered|"
    r"Base Excluded|Unavailable|Missing from Hubcap|Unavailable on Hubcap \(404\))\]\s*)+",
    re.I,
)
_SIZE_RE = re.compile(r"([\d.,]+)\s*([KMGT]?i?B)", re.I)
_UNIT = {"b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "tib": 1024 ** 4}
_SHARED_REDIST_IDS = {"228980", "228981", "228982", "228983", "228984", "228985", "228986", "228987", "228988", "228989", "228990", "229000", "229001", "229002", "229003", "229004", "229005", "229006", "229007", "229010", "229011", "229012", "229020", "229030", "229031", "229032", "229033"}
_PREFIX_SEP_RE = re.compile(r"(?:\s[-\u2013\u2014:]\s|:\s)")

_LANG_CODES = {
    "AR", "BG", "BR", "CS", "DA", "DE", "EL", "EN", "ES", "FI", "FR", "HU",
    "ID", "IT", "JA", "KO", "NL", "NO", "PL", "PT", "RO", "RU", "SV", "TH",
    "TR", "UK", "VI", "ZH", "ZH-CN", "ZH-TW", "ES-419",
}
_ARCH_RE = re.compile(r"\[(x64|x86)\]|\b(64-bit|32-bit|64\s*bit|32\s*bit)\b", re.I)
_LANG_TAG_RE = re.compile(r"\[([A-Za-z]{2}(?:-[A-Za-z]{2,3})?)\]")
_DECK_RE = re.compile(r"steam\s*deck|steamdeck|\[deck\]", re.I)


def _cfg_arch(cfg: str) -> str:
    m = _ARCH_RE.search(cfg or "")
    if not m:
        return ""
    tok = (m.group(1) or m.group(2) or "").lower()
    return "x64" if tok in ("x64", "64-bit", "64 bit") else "x86"


def _cfg_language(cfg: str) -> str:
    for m in _LANG_TAG_RE.finditer(cfg or ""):
        code = m.group(1).upper()
        if code in _LANG_CODES:
            return code
    return ""


def parse_size(text: str) -> int:
    m = _SIZE_RE.search(text or "")
    if not m:
        return 0
    try:
        return int(float(m.group(1).replace(",", "")) * _UNIT.get(m.group(2).lower(), 1))
    except ValueError:
        return 0


def fmt_size(n: int) -> str:
    from utils.text_format import format_size

    out = format_size(n)
    # Canonical renders zero/empty as "0.00 B"; this label historically showed "0 B".
    return "0 B" if out == "0.00 B" else out


def category_for(name: str, is_base: bool) -> str:
    if is_base:
        return CAT_GAME
    if _MUSIC_RE.search(name):
        return CAT_MUSIC
    if _EXTRAS_RE.search(name):
        return CAT_EXTRAS
    return CAT_DLC


def short_name(name: str, game_name: str = "") -> str:
    """Drop the game's own title from DLC names ("Call of Duty Black Ops 6 - X" -> "Black Ops 6 - X")."""
    title = re.sub(r"[\u00ae\u2122\u00a9]", "", str(game_name or "")).strip()
    clean = re.sub(r"[\u00ae\u2122\u00a9]", "", name).strip()
    if title and clean.lower().startswith(title.lower()):
        rest = clean[len(title):].lstrip(" :-\u2013\u2014").strip()
        if len(rest) >= 3:
            return rest
    return clean


@dataclass(frozen=True)
class DepotRow:
    """One classic-table row, flattened to what grouping needs - no Qt objects."""

    row: int
    depot_id: str
    kind: str = "normal"
    owner: str = ""
    cfg: str = ""
    size_text: str = ""
    owned: bool = False
    enabled: bool = True
    checked: bool = False
    tooltip: str = ""
    # Raw depot metadata (from the depot record, not the rendered cell):
    # platforms_for_depot() result, or None to derive it from the cfg text.
    platforms: Optional[Tuple[str, ...]] = None
    arch: str = ""
    language: str = ""
    steamdeck: bool = False


@dataclass
class Depot:
    row: int
    depot_id: str
    name: str
    size_text: str
    size: int
    checked: bool
    selectable: bool
    tag: str = ""
    tooltip: str = ""
    kind: str = "normal"
    platforms: Tuple[str, ...] = ALL_PLATFORMS
    arch: str = ""
    language: str = ""
    steamdeck: bool = False


@dataclass
class Group:
    key: str
    name: str
    category: str
    depots: List[Depot] = field(default_factory=list)
    full_name: str = ""

    @property
    def selectable(self) -> List[Depot]:
        return [d for d in self.depots if d.selectable]

    @property
    def checked_count(self) -> int:
        return sum(1 for d in self.depots if d.checked and d.selectable)

    @property
    def status(self) -> str:
        if self.selectable:
            return "ready"
        tags = {d.tag for d in self.depots}
        for t in ("owned", "unreleased", "no key"):
            if t in tags:
                return t
        return "owned" if not self.depots else "no key"

    @property
    def picked_size(self) -> int:
        return sum(d.size for d in self.depots if d.selectable and d.checked)

    @property
    def total_size(self) -> int:
        return sum(d.size for d in self.depots if d.selectable)


def strip_shared_prefix(groups: Dict[str, Group], app_id: str) -> None:
    """Drop the title most DLCs share ("The Witcher 3: Wild Hunt - X" -> "X").

    Store titles often differ from the game's own name, so short_name alone
    misses them. The full name stays in the tooltip.
    """
    dlcs = [g for k, g in groups.items() if k != app_id]
    if len(dlcs) < 2:
        return

    def _norm(t: str) -> str:
        return re.sub(r"[^a-z0-9]", "", t.lower())

    def _heads(name: str):
        # (normalised title, cut position) at every " - " / ": " in the name
        return [(_norm(name[:m.start()]), m.end()) for m in _PREFIX_SEP_RE.finditer(name)
                if m.start() >= 6 and len(name[m.end():].strip()) >= 3]

    counts: Dict[str, int] = {}
    for g in dlcs:
        for h in {h for h, _ in _heads(g.name)}:
            counts[h] = counts.get(h, 0) + 1
    shared = [h for h, n in counts.items() if n >= 2 and n >= 0.6 * len(dlcs)]
    if not shared:
        return
    head = max(shared, key=len)  # the longest title most DLCs start with
    for g in dlcs:
        cut = next((c for h, c in _heads(g.name) if h == head), 0)
        if not cut:
            continue
        title = g.name[:cut]
        g.full_name = g.name
        g.name = g.name[cut:].strip()
        for d in g.depots:
            if title in d.name:
                d.name = d.name.replace(title, "", 1).strip()


def group_depots(
    rows: Iterable[DepotRow],
    app_id,
    *,
    catalog: Optional[Dict] = None,
    game_name: str = "",
    missing_info: Optional[Dict] = None,
) -> Dict[str, Group]:
    """Group row snapshots by content: base game, the DLC app owning a depot,
    the DLC app a license row is, or one group per unmapped DLC name."""
    app_id = str(app_id)
    catalog = {str(k): str(v) for k, v in (catalog or {}).items()}
    groups: Dict[str, Group] = {}
    for snap in rows:
        kind = str(snap.kind or "normal")
        if kind == "expander":
            continue
        did = str(snap.depot_id or "").strip()
        owner = str(snap.owner or "").strip()
        cfg = snap.cfg or ""
        size_text = snap.size_text or ""
        if kind == "missing" and (not owner or owner == did):
            # Missing rows carry their DLC in missing_depots_info, not the table.
            minfo = (missing_info or {}).get(did) or {}
            owner = str(minfo.get("dlcappid") or owner or "").strip()
        is_dlc = (
            (owner and owner != app_id and owner != did)
            or did in catalog
            or "[DLC" in cfg[:48].upper()
        )
        # Depot rows read exactly like the classic table (OS / arch / DLC /
        # language tags kept); only status prefixes become pills.
        label = _STATUS_PREFIX_RE.sub("", cfg).strip() or f"Depot {did}"
        clean = short_name(_TAG_PREFIX_RE.sub("", cfg).strip(), game_name) or f"Depot {did}"
        if not is_dlc:
            key = app_id
        elif owner and owner not in (app_id, did):
            key = owner                      # depot mapped to its DLC app
        elif did in catalog:
            key = did                        # the DLC app itself (license / DlcData row)
        else:
            # Unmapped DLC content split across several depots (per language /
            # OS) under one name: one group, not N identical rows.
            key = "name:" + clean.lower()

        # Raw metadata: the snapshot's record-derived values win; a bare
        # snapshot (tests, license rows) derives what it can from the cfg text.
        plats = tuple(snap.platforms) if snap.platforms is not None else platforms_for_depot({"desc": cfg})
        arch = snap.arch or _cfg_arch(cfg)
        language = snap.language or _cfg_language(cfg)
        steamdeck = bool(snap.steamdeck or _DECK_RE.search(cfg))

        tag = ""
        if snap.owned:
            tag = "owned"
        elif kind == "unreleased" or "[Unreleased]" in cfg:
            tag = "unreleased"
        elif kind == "dlc_base_locked":
            tag = "base locked"
        elif kind == "missing":
            tag = "no key"
        elif kind == "hidden_depot":
            # Specific OS where known; "other OS" only when the platform is
            # truly unknown (oslist named something outside the known four).
            if not plats:
                tag = "other OS"
            elif len(plats) == 1 and plats != ALL_PLATFORMS:
                tag = plats[0]
            elif plats == ALL_PLATFORMS:
                tag = "shared"
            # multi-platform hidden depots carry their OS badges, no OS tag
        elif did in _SHARED_REDIST_IDS:
            tag = "shared"
        elif size_text.strip().lower() == "dlcdata":
            tag = "license"
        selectable = kind in ("normal", "hidden_depot") and snap.enabled

        g = groups.get(key)
        if g is None:
            if key == app_id:
                gname = "Depots"
            else:
                gname = short_name(_TAG_PREFIX_RE.sub("", catalog.get(key) or clean).strip(), game_name)
                if key.startswith("name:"):
                    gname = clean
            g = groups[key] = Group(key, gname, category_for(gname, key == app_id))
        g.depots.append(Depot(
            row=snap.row, depot_id=did, name=label,
            size_text="" if tag == "license" else size_text, size=parse_size(size_text),
            checked=snap.checked, selectable=selectable, tag=tag, tooltip=snap.tooltip or "",
            kind=kind, platforms=plats, arch=arch, language=language, steamdeck=steamdeck,
        ))
    if app_id not in groups:
        groups[app_id] = Group(app_id, "Depots", CAT_GAME)
    strip_shared_prefix(groups, app_id)
    return groups


def group_sort_key(g: Group, app_id) -> Tuple:
    order = {"ready": 0, "owned": 1, "no key": 2, "unreleased": 3}
    return (CAT_ORDER.index(g.category), g.key != str(app_id), order.get(g.status, 9), g.name.lower())


def ordered_groups(groups: Dict[str, Group], app_id, filter_text: str = "") -> List[Group]:
    flt = (filter_text or "").lower()
    out = [
        g for g in groups.values()
        if not flt
        or flt in g.name.lower()
        or flt in g.key.lower()
        or any(flt in d.name.lower() or flt in d.depot_id.lower() for d in g.depots)
    ]
    out.sort(key=lambda g: group_sort_key(g, app_id))
    return out


def ordered_depots(groups: Dict[str, Group], app_id, filter_text: str = "") -> List[Tuple[str, Depot]]:
    """Every depot, grouped in content-list order: [(group_key, depot), ...]."""
    flt = (filter_text or "").lower()
    out = []
    for g in sorted(groups.values(), key=lambda g: group_sort_key(g, app_id)):
        if not flt or flt in g.name.lower() or flt in g.key.lower():
            out.extend((g.key, d) for d in g.depots)
        else:
            out.extend(
                (g.key, d) for d in g.depots
                if flt in d.name.lower() or flt in d.depot_id.lower()
            )
    return out
