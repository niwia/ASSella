#!/usr/bin/env python3
"""
SLSsteam config.yaml cleanup & update tool
==========================================
Fetches the latest default config template from the SLSsteam GitHub repo,
parases your existing config.yaml, and produces a perfectly-formatted output
that carries over ALL your personal values into the new template structure.

This tool is fully self-adapting: key types are inferred automatically from:
  1. Inline default values in the template (scalar detection)
  2. Commented-out examples in the template header (list vs map detection)
  3. The structure of your own config.yaml for any remaining unknowns

No manual updates are needed when the SLSsteam developer adds or removes keys.

Preserved exactly as-is (with normalized spacing):
  - AdditionalApps / AppIds / FakeOffline  list items + their inline comments
  - FakeAppIds / AppTokens mapping entries + their inline comments
  - GameTitles / SubscriptionTimestamps / DlcData / DenuvoGames entries
  - All scalar settings (DisableFamilyShareLock, LogLevel, FakeEmail, etc.)
  - IdleStatus sub-map

Cleaned automatically:
  - Duplicate AppToken / mapping keys → deduplicated (last value wins)
  - Extra spaces before inline comments → normalized to one space
  - Trailing whitespace on every line
  - All template comments are preserved verbatim

Usage:
    python3 assfixer.py [OPTIONS]

Options:
    --config PATH         Path to config.yaml (default: auto-detected)
    --output PATH         Where to write the result (default: overwrites --config after backup)
    --dry-run             Print result to stdout, don't write to disk
    --no-backup           Skip creating a .bak backup before writing
    --validate-only       Only check for errors in your current config, don't write
    --no-resolve-names    Skip outbound SteamCMD API calls for game name resolution
    --template-url URL    Override the GitHub raw URL for the default config template
    --manifests APPID     Query SteamCMD API for an AppID's depot manifests, and print them as a YAML snippet
    --version             Show version and exit
"""

import argparse
import json
import logging
import os
import re
import shutil
import sys
import textwrap
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List, Dict, Tuple, Set

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────
# Version
# ──────────────────────────────────────────────────────────────

VERSION = "3.2.2"

boot_status = None
boot_issues = []

# ──────────────────────────────────────────────────────────────
# Path / URL constants
# ──────────────────────────────────────────────────────────────

FLATPAK_STEAM_INSTALL_DIR = (
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".steam" / "steam"
)
FLATPAK_CONFIG_PATH = (
    Path.home() / ".var" / "app" / "com.valvesoftware.Steam"
    / ".config" / "SLSsteam" / "config.yaml"
)
NATIVE_CONFIG_PATH  = Path.home() / ".config" / "SLSsteam" / "config.yaml"
DEFAULT_CONFIG_PATH = (
    FLATPAK_CONFIG_PATH if FLATPAK_STEAM_INSTALL_DIR.exists() else NATIVE_CONFIG_PATH
)

# Primary template is res/config.yaml (clean YAML), with fallback to src/config_default.hpp (C++ embedded).
TEMPLATE_SOURCE_URL = (
    "https://raw.githubusercontent.com/AceSLS/SLSsteam/main/res/config.yaml"
)
FALLBACK_TEMPLATE_SOURCE_URL = (
    "https://raw.githubusercontent.com/AceSLS/SLSsteam/main/src/config_default.hpp"
)

TEMPLATE_TIMEOUT  = 15   # seconds – GitHub raw file download
STEAM_API_TIMEOUT =  5   # seconds – per-game name lookups (many in parallel)

# How many rotated copies of config.yaml repair keeps (`.bak`, `.bak2`, `.bak3`).
_MAX_BACKUPS = 3
# The boot check runs on every launch; a successful upstream fetch is reused
# for this long so a normal start-up does not touch the network at all.
_BOOT_TEMPLATE_TTL = 24 * 60 * 60


def extract_template_yaml(raw_text: str) -> str:
    """Extract YAML text, whether downloaded directly from res/config.yaml or embedded in C++ header."""
    if not raw_text:
        return ""
    m = re.search(r'R"\((.+?)\)"', raw_text, re.DOTALL)
    return m.group(1) if m else raw_text

# ──────────────────────────────────────────────────────────────
# Key type constants
# ──────────────────────────────────────────────────────────────

TYPE_SCALAR       = "scalar"        # single value (yes/no, number, string)
TYPE_LIST         = "list"          # sequence of `  - item` entries
TYPE_MAP          = "map"           # mapping of `  key: value` entries
TYPE_MAP_OF_LISTS = "map_of_lists"  # mapping whose values are sub-lists
TYPE_SUBMAP       = "submap"        # fixed-key sub-map (e.g. IdleStatus)
TYPE_UNKNOWN      = "unknown"       # auto-detected at parse time from user data

# These map keys expect numeric (integer) values — used for sanity-checking.
# This list rarely changes since it reflects Steam's numeric ID system.
NUMERIC_VALUE_MAP_KEYS = {
    "AppTokens", "FakeAppIds", "SubscriptionTimestamps",
    "ManifestIds", "DlcData",
}

# Known plugin keys (e.g. from download.lua plugin) that are valid extensions:
KNOWN_PLUGIN_KEYS = {
    "AdditionalDepots": TYPE_LIST,
    "DecryptionKeys": TYPE_MAP,
}

IDLE_STATUS_KEY = "IdleStatus"

# ──────────────────────────────────────────────────────────────
# Colours / logging helpers
# ──────────────────────────────────────────────────────────────

RED    = "\033[91m"
YELLOW = "\033[93m"
GREEN  = "\033[92m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

def _is_tty(stream) -> bool:
    if stream is None or not hasattr(stream, "isatty"):
        return False
    try:
        return bool(stream.isatty())
    except (ValueError, OSError) as e:
        logger.debug(f"Stream isatty check failed: {e}")
        return False

def info(msg: str) -> None:
    logger.info(msg)
    if _is_tty(sys.stdout):
        print(f"{CYAN}[INFO]{RESET}  {msg}")
    else:
        print(f"[INFO]  {msg}")

def ok(msg: str) -> None:
    logger.info(f"[OK] {msg}")
    if _is_tty(sys.stdout):
        print(f"{GREEN}[OK]{RESET}    {msg}")
    else:
        print(f"[OK]    {msg}")

def warn(msg: str) -> None:
    logger.warning(msg)
    if _is_tty(sys.stderr):
        print(f"{YELLOW}[WARN]{RESET}  {msg}")
    else:
        print(f"[WARN]  {msg}")

def error(msg: str) -> None:
    logger.error(msg)
    if _is_tty(sys.stderr):
        print(f"{RED}[ERROR]{RESET} {msg}", file=sys.stderr)
    else:
        print(f"[ERROR] {msg}", file=sys.stderr)

# ──────────────────────────────────────────────────────────────
# Formatting / sanitization helpers
# ──────────────────────────────────────────────────────────────

_TITLE_RE = re.compile(r'[^\x20-\x7E]')

def sanitize_title(s: str) -> str:
    s = _TITLE_RE.sub("", s).strip().strip('"\'')
    if not s:
        return '""'
    needs_quotes = any(c in s for c in (':', '#', '"', "'", '[', ']', '{', '}'))
    if needs_quotes:
        s = s.replace('"', '\\"')
        return f'"{s}"'
    return s


# ──────────────────────────────────────────────────────────────
# Network helpers
# ──────────────────────────────────────────────────────────────

def _fetch_url(url: str, timeout: int) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": f"ASSfixer/{VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _template_cache_path() -> Path:
    """Where the last downloaded upstream template is kept."""
    return Path.home() / ".config" / "SLSsteam" / "sls_config_template.yaml"


def get_bundled_or_cached_template() -> Optional[str]:
    """Retrieve template from local user cache or bundled resources."""
    cache_path = _template_cache_path()
    if cache_path.is_file():
        try:
            txt = cache_path.read_text(encoding="utf-8")
            if txt and len(txt) > 200:
                return txt
        except Exception as e:
            logger.debug(f"[AssFixer] Could not read cached template from {cache_path}: {e}")

    try:
        from utils.helpers import get_base_path
        bundled = get_base_path() / "res" / "sls_config_template.yaml"
        if bundled.is_file():
            txt = bundled.read_text(encoding="utf-8")
            if txt and len(txt) > 200:
                return txt
    except Exception as e:
        logger.debug(f"[AssFixer] Could not load bundled template via get_base_path: {e}")

    cand = Path(__file__).resolve().parent.parent / "res" / "sls_config_template.yaml"
    if cand.is_file():
        try:
            txt = cand.read_text(encoding="utf-8")
            if txt and len(txt) > 200:
                return txt
        except Exception as e:
            logger.debug(f"[AssFixer] Could not load candidate template from {cand}: {e}")
    return None


def get_boot_template() -> str:
    """Return the upstream template for the boot check, reusing a recent fetch.

    ``run_boot_config_check`` runs on every launch; refetching a 34 KB file from
    GitHub each time is wasteful and leaves start-up blocked on the network.
    A successful download is reused for ``_BOOT_TEMPLATE_TTL``; a failure
    (offline) falls back to the local cache written by ``fetch_template``.
    Raises RuntimeError when neither is available.
    """
    cache_path = _template_cache_path()
    try:
        if cache_path.is_file() and (time.time() - cache_path.stat().st_mtime) < _BOOT_TEMPLATE_TTL:
            cached = cache_path.read_text(encoding="utf-8", errors="replace")
            if cached and len(cached) > 200:
                logger.debug(f"[AssFixer] Using template cached at {cache_path}")
                return cached
    except OSError as e:
        logger.debug(f"[AssFixer] Could not read template cache {cache_path}: {e}")

    try:
        return fetch_template()
    except RuntimeError:
        local_tmpl = get_bundled_or_cached_template()
        if local_tmpl:
            logger.info("[AssFixer] Using local cached/bundled SLSsteam config template.")
            return local_tmpl
        raise


def fetch_template(url: str = TEMPLATE_SOURCE_URL) -> str:
    """Download upstream template (YAML or C++ embedded) and return the YAML template, with offline/cache fallback."""
    raw = None
    cache_path = _template_cache_path()

    try:
        from utils.network_status import is_internet_available

        if not is_internet_available():
            raise ConnectionError("offline (no internet connectivity)")
        raw = _fetch_url(url, min(TEMPLATE_TIMEOUT, 8))
        tmpl = extract_template_yaml(raw)
        if tmpl and len(tmpl) > 200:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(tmpl, encoding="utf-8")
            except Exception as w_err:
                logger.debug(f"[AssFixer] Could not update template cache: {w_err}")
            return tmpl
    except Exception as exc:
        logger.info(f"[AssFixer] Upstream template fetch failed ({exc}), checking local cache / bundled template...")

    # Fallback to local cache or bundled template
    local_tmpl = get_bundled_or_cached_template()
    if local_tmpl:
        logger.info("[AssFixer] Using local cached/bundled SLSsteam config template.")
        return local_tmpl

    raise RuntimeError("Could not fetch upstream template and no local cached template was available.")


# ──────────────────────────────────────────────────────────────
# Dynamic key-type inference
# ──────────────────────────────────────────────────────────────

def _infer_block_type(lines: list, start: int, end: int) -> str:
    """Classify the indented block beginning at ``lines[start]``.

    One implementation for both inference passes (template body and commented
    examples), so the two cannot disagree about a key such as ``DlcData``,
    whose children are themselves mappings and must be read as a map.
    """
    child = lines[start].strip().lstrip("#").strip()
    if child.startswith("- ") or child == "-":
        return TYPE_LIST

    child_m = re.match(r'^([^:]+):\s*(.*)', child)
    if not child_m:
        return TYPE_UNKNOWN

    # Keyed children: a grandchild decides between map-of-lists, map and the
    # fixed-key submap shape; a child with no value and no descendants is a map.
    k = start + 1
    while k < end and (not lines[k].strip() or lines[k].strip().startswith("#")):
        k += 1
    if k < end and lines[k][:1] in (" ", "\t"):
        grandchild = lines[k].strip().lstrip("#").strip()
        if grandchild.startswith("- ") or grandchild == "-":
            return TYPE_MAP_OF_LISTS
    return TYPE_MAP


def _parse_commented_examples(raw_hpp: str) -> dict:
    """
    Parse commented-out YAML examples from the template header to infer
    the type of keys that would otherwise be ambiguous (empty defaults).
    """
    inferred: dict[str, str] = {}
    lines = raw_hpp.splitlines()

    i = 0
    while i < len(lines):
        m = re.match(r'^#([A-Za-z][A-Za-z0-9_]*)\s*:\s*$', lines[i].strip())
        if not m:
            i += 1
            continue

        key = m.group(1)
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or lines[j].strip() == "#"):
            j += 1

        if j < len(lines):
            inferred[key] = _infer_block_type(lines, j, len(lines))
        i += 1

    return inferred


def infer_key_types(raw_hpp: str) -> dict:
    """
    Auto-discover the type of every top-level config key without any external
    hints file. Uses two passes:
    Pass 1 — Template body: keys with non-empty defaults are detected as scalars;
              keys with indented children are detected as list/map/submap.
    Pass 2 — Template header comments: looks for commented-out example blocks.
    """
    comment_hints = _parse_commented_examples(raw_hpp)
    template_yaml = extract_template_yaml(raw_hpp)

    key_types: dict[str, str] = {}
    lines = template_yaml.splitlines()
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue

        m2 = re.match(r'^([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)', line)
        if not m2:
            i += 1
            continue

        key   = m2.group(1)
        value = m2.group(2).strip()

        if value and not value.startswith("#") and not _is_inline_empty_container(value):
            key_types[key] = TYPE_SCALAR
            i += 1
            continue

        j = i + 1
        while j < n and (not lines[j].strip() or lines[j].strip().startswith("#")):
            j += 1

        if j < n and lines[j].startswith("  "):
            key_types[key] = _infer_block_type(lines, j, n)
        else:
            key_types[key] = comment_hints.get(key, TYPE_UNKNOWN)

        i += 1

    key_types.update(KNOWN_PLUGIN_KEYS)
    return key_types


# ──────────────────────────────────────────────────────────────
# ConfigEntry
# ──────────────────────────────────────────────────────────────

@dataclass
class ConfigEntry:
    key: Optional[str]   # None for list items
    val: str             # raw value string (may include inline comment)

    def __hash__(self):
        return hash((self.key, self.val.split("#")[0].strip()))

    def __eq__(self, other):
        if not isinstance(other, ConfigEntry):
            return NotImplemented
        return (self.key == other.key and
                self.val.split("#")[0].strip() == other.val.split("#")[0].strip())


# ──────────────────────────────────────────────────────────────
# SimpleYAMLReader
# ──────────────────────────────────────────────────────────────

def _is_inline_empty_container(value: str) -> bool:
    """True for ``{}`` / ``[]`` written inline, which say nothing about shape."""
    return value.strip() in ("{}", "[]")


class SimpleYAMLReader:
    def __init__(self, key_types: Optional[dict] = None, lenient: bool = True):
        self._key_types = key_types or {}
        self._lenient   = lenient

    def _ktype(self, key: str) -> str:
        return self._key_types.get(key, TYPE_UNKNOWN)

    def parse(self, text: str) -> dict:
        lines = text.splitlines()
        result: dict = {}
        i = 0
        n = len(lines)

        while i < n:
            line = lines[i]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                i += 1
                continue

            m = re.match(r'^([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)', line)
            if not m:
                i += 1
                continue

            key   = m.group(1)
            value = m.group(2).strip()
            ktype = self._ktype(key)

            if value and not value.startswith("#"):
                # An empty container written inline (``AppIds: {}``) says nothing
                # about the key's real shape, so keep reading the indented block
                # that follows - otherwise ``AppIds: {}`` in the template types
                # the key as a scalar and the user's list is dropped on merge.
                if not _is_inline_empty_container(value):
                    if ktype == TYPE_LIST:
                        result[key] = self._parse_scalar_as_list(value)
                    elif ktype == TYPE_MAP:
                        result[key] = self._parse_scalar_as_map(key, value)
                    else:
                        result[key] = self._clean_scalar(value)
                    i += 1
                    continue
                i += 1

            children_start = i + 1

            if ktype == TYPE_SCALAR:
                # The template typed this key as a scalar (usually from an inline
                # ``{}``), yet an indented block follows. What is written wins over
                # the inferred type: otherwise the user's list is dropped on merge.
                ktype = TYPE_UNKNOWN

            if ktype == TYPE_LIST:
                items, i = self._read_list(lines, children_start, n, key)
                if not items and self._lenient:
                    items, i = self._salvage_block(lines, children_start, n, key, expect_list=True)
                result[key] = items

            elif ktype in (TYPE_MAP, TYPE_MAP_OF_LISTS):
                mapping, i = self._read_map(lines, children_start, n, key, ktype)
                if not mapping and self._lenient:
                    mapping, i = self._salvage_block(lines, children_start, n, key, expect_list=False)
                result[key] = mapping

            elif key == IDLE_STATUS_KEY or ktype == TYPE_SUBMAP:
                submap, i = self._read_submap(lines, children_start, n)
                result[key] = submap

            elif ktype == TYPE_SCALAR:
                result[key] = None
                i += 1

            else:
                j = children_start
                while j < n and (not lines[j].strip() or lines[j].strip().startswith("#")):
                    j += 1

                if j < n and lines[j].startswith("  ") and not lines[j].strip().startswith("#"):
                    child = lines[j].strip()
                    if child.startswith("- ") or child == "-":
                        items, i = self._read_list(lines, children_start, n, key)
                        result[key] = items
                    else:
                        mapping, i = self._read_map(lines, children_start, n, key, TYPE_MAP)
                        result[key] = mapping
                elif self._lenient:
                    block, i = self._salvage_block(lines, children_start, n, key)
                    result[key] = block
                else:
                    result[key] = None
                    i += 1

        return result

    def _read_list(self, lines, start, n, parent_key) -> tuple:
        items = []
        i = start
        while i < n:
            line = lines[i]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                i += 1
                continue
            if not line.startswith(" "):
                break
            m = re.match(r'^\s+-\s+(.*)', line)
            if not m:
                break
            raw = m.group(1).strip()
            m2 = re.match(r'^([0-9]+)\s*(#.*)?$', raw)
            if m2:
                num, comment = m2.group(1), m2.group(2)
                entry_val = f"{num} {comment.strip()}" if comment else num
            else:
                entry_val = raw
            items.append(ConfigEntry(None, entry_val))
            i += 1
        return items, i

    def _salvage_block(
        self, lines, start: int, n: int, parent_key: str,
        expect_list: Optional[bool] = None
    ) -> tuple:
        map_entries:  dict = {}
        list_entries: list = []
        discarded:    int  = 0
        i = start

        while i < n:
            line     = lines[i]
            stripped = line.strip()

            if not stripped:
                i += 1
                continue

            if (not line.startswith(" ")
                    and re.match(r'^[A-Za-z][A-Za-z0-9_]*\s*:', line)):
                break

            if stripped.startswith("#"):
                i += 1
                continue

            clean_m = re.match(r'^[^A-Za-z0-9]*(\d.*|[A-Za-z].*)', stripped)
            clean = clean_m.group(1).strip() if clean_m else ""
            if not clean:
                i += 1
                continue

            m_map_num = re.match(r'^(\d+)\s*:\s*(\d+)\s*(#.*)?$', clean)
            if m_map_num:
                k, v, cmt = m_map_num.group(1), m_map_num.group(2), m_map_num.group(3)
                entry_val = f"{v} {cmt.strip()}" if cmt else v
                map_entries[k] = ConfigEntry(k, entry_val)
                i += 1
                continue

            m_map_str = re.match(r'^([\w]+)\s*:\s*(.+)$', clean)
            if m_map_str:
                k, v = m_map_str.group(1), m_map_str.group(2).strip()
                if expect_list is not True:
                    cleaned_v = self._clean_map_value(parent_key, v)
                    if cleaned_v is not None:
                        map_entries[k] = ConfigEntry(k, cleaned_v)
                        i += 1
                        continue

            m_list = re.match(r'^(?:-\s+)?(\d+)\s*(#.*)?$', clean)
            if m_list:
                num, cmt = m_list.group(1), m_list.group(2)
                entry_val = f"{num} {cmt.strip()}" if cmt else num
                if ":" not in clean:
                    if expect_list is not False and not map_entries:
                        list_entries.append(ConfigEntry(None, entry_val))
                    else:
                        warn(f"  {parent_key}: discarding orphaned value '{num}' (no key:value pair)")
                        discarded += 1
                i += 1
                continue

            warn(f"  {parent_key}: discarding unrecognized entry: '{stripped[:60]}'")
            discarded += 1
            i += 1

        total_salvaged = len(map_entries) + len(list_entries)
        if total_salvaged or discarded:
            if total_salvaged:
                info(f"  {parent_key}: salvaged {total_salvaged} entr{'y' if total_salvaged == 1 else 'ies'}"
                     f" from malformed block{f', discarded {discarded} invalid line(s)' if discarded else ''}")
            else:
                warn(f"  {parent_key}: could not salvage any valid entries ({discarded} invalid line(s) discarded)")

        if map_entries:
            return map_entries, i
        if list_entries:
            return list_entries, i
        return None, i

    def _read_map(self, lines, start, n, parent_key, ktype) -> tuple:
        result_map: dict = {}
        i = start
        while i < n:
            line = lines[i]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                i += 1
                continue
            if not line.startswith(" "):
                break
            mm = re.match(r'^\s+([^:]+):\s*(.*)', line)
            if not mm:
                i += 1
                continue
            k   = mm.group(1).strip()
            val = mm.group(2).strip()
            if not k:
                i += 1
                continue

            if ktype == TYPE_MAP_OF_LISTS:
                sub: list = []
                i += 1
                while i < n:
                    sub_line = lines[i]
                    if not sub_line.strip() or sub_line.strip().startswith("#"):
                        i += 1
                        continue
                    if not sub_line.startswith("    "):
                        break
                    m_sub = re.match(r'^\s+-\s+([0-9]+)\s*(#.*)?$', sub_line)
                    if m_sub:
                        num     = m_sub.group(1)
                        comment = m_sub.group(2)
                        raw_sub = f"{num} {comment.strip()}" if comment else num
                        sub.append(ConfigEntry(None, raw_sub))
                        i += 1
                    else:
                        break
                result_map[k] = sub if sub else None
            elif not val:
                # ``DlcData:`` > ``  620:`` > ``    621: "Portal"`` - a block keyed
                # by AppID. Reading it as a flat map would drop the parent AppID,
                # so keep the nesting as-is.
                nested, next_i = self._read_map(lines, i + 1, n, parent_key, ktype)
                result_map[k] = nested if nested else None
                i = next_i
            else:
                cleaned = self._clean_map_value(parent_key, val)
                if cleaned is not None:
                    result_map[k] = ConfigEntry(k, cleaned)
                i += 1

        return result_map, i

    def _read_submap(self, lines, start, n) -> tuple:
        sub: dict = {}
        i = start
        while i < n:
            line = lines[i]
            if not line.strip() or line.strip().startswith("#"):
                i += 1
                continue
            if not line.startswith(" "):
                break
            mm = re.match(r'^\s+([^:]+):\s*(.*)', line)
            if not mm:
                i += 1
                continue
            sub[mm.group(1).strip()] = mm.group(2).strip()
            i += 1
        return sub, i

    def _clean_scalar(self, val: str) -> str:
        val = val.strip()
        m = re.match(r'^([^#]+?)\s*(#.*)?$', val)
        if not m:
            return val
        v   = m.group(1).strip()
        cmt = m.group(2)
        return f"{v} {cmt.strip()}" if cmt else v

    def _clean_map_value(self, parent_key: str, val: str) -> Optional[str]:
        if not val or val.startswith("#"):
            return None
        m = re.match(r'^([^#\s]+)\s*(#.*)?$', val)
        if not m:
            return None
        v_part  = m.group(1).strip()
        comment = m.group(2)

        if parent_key in NUMERIC_VALUE_MAP_KEYS:
            is_valid_numeric = v_part.isdigit() or (
                v_part.startswith(("0x", "0X"))
                and all(c in "0123456789abcdefABCDEF" for c in v_part[2:])
            )
            if not is_valid_numeric:
                if v_part.startswith("TOKEN_") or "TEST" in v_part.upper():
                    # Synthetic test placeholder leaked into config — safely prune it
                    logger.debug(f"  {parent_key}: pruned invalid test token '{v_part}'")
                    return None
                warn(f"  {parent_key}: unexpected non-numeric value '{v_part}' — keeping as-is")

        if parent_key == "GameTitles":
            v_part = sanitize_title(v_part)

        return f"{v_part} {comment.strip()}" if comment else v_part

    def _parse_scalar_as_list(self, val: str) -> list:
        val = val.strip().strip("[]")
        result = []
        for part in val.split(","):
            part = part.strip()
            m    = re.match(r'^([0-9]+)\s*(#.*)?$', part)
            if m:
                num, comment = m.group(1), m.group(2)
                result.append(ConfigEntry(None, f"{num} {comment.strip()}" if comment else num))
        return result

    def _parse_scalar_as_map(self, parent_key: str, val: str) -> dict:
        val    = val.strip().strip("{}")
        result = {}
        for part in val.split(","):
            part = part.strip()
            mm   = re.match(r'^([^:]+):\s*(.*)', part)
            if not mm:
                continue
            k = mm.group(1).strip()
            v = mm.group(2).strip()
            if not k.isdigit():
                continue
            cleaned = self._clean_map_value(parent_key, v)
            if cleaned is not None:
                result[k] = ConfigEntry(k, cleaned)
        return result


# ──────────────────────────────────────────────────────────────
# Deduplication helpers
# ──────────────────────────────────────────────────────────────

def dedup_list(items: list) -> list:
    seen = {}
    for entry in items:
        val = entry.val if isinstance(entry, ConfigEntry) else str(entry)
        val_parts = val.split()
        if not val_parts:
            continue
        num = val_parts[0]
        if num not in seen:
            seen[num] = entry
        else:
            prev_entry = seen[num]
            prev_val = prev_entry.val if isinstance(prev_entry, ConfigEntry) else str(prev_entry)
            if "#" in val and "#" not in prev_val:
                seen[num] = entry
    return list(seen.values())


def dedup_map(mapping: dict) -> dict:
    return dict(mapping)


# ──────────────────────────────────────────────────────────────
# Steam name resolver (SteamCMD API with DLC Recognition)
# ──────────────────────────────────────────────────────────────

_app_details_cache: dict[str, tuple[str, Optional[str], Optional[list[str]]]] = {
    "480": ("Spacewar", None, [])
}

def get_app_details(appid: str) -> tuple[str, Optional[str], Optional[list[str]]]:
    """
    Query the SteamCMD API for an app's display name, parent app ID (if DLC), and any list of DLCs.
    Returns (name, parent_appid, list_of_dlcs).
    """
    if not appid:
        return "", None, None
    if appid in _app_details_cache:
        return _app_details_cache[appid]

    url = f"https://api.steamcmd.net/v1/info/{appid}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=STEAM_API_TIMEOUT) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("status") == "success":
                app_info = res.get("data", {}).get(appid, {})
                name = app_info.get("common", {}).get("name") or app_info.get("name")

                # Check if it's a DLC and get parent
                app_type = app_info.get("common", {}).get("type") or app_info.get("extended", {}).get("type")
                parent = app_info.get("common", {}).get("parent") or app_info.get("extended", {}).get("dlcforappid")

                is_dlc = (app_type and str(app_type).upper() == "DLC") or parent
                parent_id = str(parent) if parent else None

                dlc_list = None
                dlc_raw = app_info.get("extended", {}).get("listofdlc")
                if dlc_raw:
                    dlc_list = [d.strip() for d in str(dlc_raw).split(",") if d.strip()]

                if name:
                    _app_details_cache[appid] = (name, parent_id if is_dlc else None, dlc_list)
                    return _app_details_cache[appid]
    except Exception:
        pass

    _app_details_cache[appid] = ("", None, None)
    return "", None, None


def get_formatted_name(appid: str) -> str:
    """
    Get Fully formatted game name (including [DLC] tag and parent game name if applicable).
    """
    name, parent_id, _ = get_app_details(appid)
    if not name:
        return ""

    if parent_id:
        parent_name, _, _ = get_app_details(parent_id)
        if parent_name:
            return f"[DLC] {name} / {parent_name}"
        else:
            return f"[DLC] {name}"

    return name


def is_generic_or_missing_comment(raw_value: str) -> bool:
    if "#" not in raw_value:
        return True
    comment = raw_value.split("#", 1)[1].strip()
    if not comment:
        return True
    if re.match(r'^(App\s*\d+|unknown|untitled|placeholder)$', comment, re.IGNORECASE):
        return True
    return False


def get_depot_to_app_map() -> Dict[str, Tuple[str, str]]:
    """Build a mapping of {depot_id: (game_name, appid)} from plugin_library.json and db."""
    depot_map = {}
    try:
        from utils.plugin_games import load_plugin_library
        lib = load_plugin_library()
        for appid, data in lib.items():
            gname = data.get("name", f"App {appid}")
            for did in data.get("depots", []):
                depot_map[str(did)] = (gname, str(appid))
            for did in data.get("keys", {}).keys():
                depot_map[str(did)] = (gname, str(appid))
    except Exception:
        pass

    try:
        from utils.helpers import get_base_path
        import sqlite3
        base = get_base_path()
        db_path = base / "db" / "steam_headers.db"
        if db_path.exists():
            conn = sqlite3.connect(str(db_path))
            cur = conn.cursor()
            cur.execute("SELECT appid, name FROM apps")
            for appid, name in cur.fetchall():
                depot_file = base / "depots" / f"{appid}.depot"
                if depot_file.exists():
                    try:
                        with open(depot_file, "r", encoding="utf-8", errors="ignore") as df:
                            for line in df:
                                m = re.match(r"^(\d+)", line.strip())
                                if m and m.group(1) not in depot_map:
                                    depot_map[m.group(1)] = (name or f"App {appid}", str(appid))
                    except Exception:
                        pass
            conn.close()
    except Exception:
        pass

    return depot_map


def resolve_missing_names(config_data: dict) -> None:
    tasks = []

    def collect(entries):
        if isinstance(entries, list):
            for e in entries:
                if isinstance(e, ConfigEntry) and is_generic_or_missing_comment(e.val):
                    tasks.append(e)
        elif isinstance(entries, dict):
            for v in entries.values():
                if isinstance(v, ConfigEntry) and is_generic_or_missing_comment(v.val):
                    tasks.append(v)

    for val in config_data.values():
        collect(val)

    if not tasks:
        return

    depot_map = get_depot_to_app_map()
    info(f"Resolving {len(tasks)} game name(s) in parallel via SteamCMD...")

    # Extract numeric AppIDs for lookups
    all_ids = set()
    for entry in tasks:
        raw_val = entry.val.split("#")[0].strip()
        if raw_val.isdigit() and raw_val not in depot_map:
            all_ids.add(raw_val)
        if entry.key and entry.key.isdigit() and entry.key not in depot_map:
            all_ids.add(entry.key)

    uncached = {aid for aid in all_ids if aid not in _app_details_cache}

    if uncached:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(get_app_details, aid): aid for aid in uncached}
            for fut in as_completed(futures):
                pass

    for entry in tasks:
        raw_val = entry.val.split("#")[0].strip()

        # DecryptionKeys map entry: key is depot_id, val is hex key
        if entry.key and entry.key.isdigit() and len(raw_val) == 64:
            if entry.key in depot_map:
                gname, _ = depot_map[entry.key]
                entry.val = f"{raw_val} # {gname}"
            continue

        if entry.key and entry.key.isdigit() and raw_val.isdigit():
            # Map entry (FakeAppIds AppId: FakeAppId)
            src_name = get_formatted_name(entry.key)
            tgt_name = get_formatted_name(raw_val)
            if src_name:
                comment = f"{src_name} → {tgt_name}" if tgt_name else src_name
                entry.val = f"{raw_val} # {comment}"
        elif raw_val.isdigit():
            # Check if this raw_val is in depot_map (AdditionalDepots)
            if raw_val in depot_map:
                gname, _ = depot_map[raw_val]
                entry.val = f"{raw_val} # {gname} ({raw_val})"
            else:
                # List entry (AdditionalApps etc.)
                name = get_formatted_name(raw_val)
                if name:
                    entry.val = f"{raw_val} # {name}"


# ──────────────────────────────────────────────────────────────
# Depot Manifest Resolution
# ──────────────────────────────────────────────────────────────

def fetch_raw_app_info(appid: str) -> Optional[dict]:
    url = f"https://api.steamcmd.net/v1/info/{appid}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=STEAM_API_TIMEOUT) as resp:
            res = json.loads(resp.read().decode("utf-8"))
            if res.get("status") == "success":
                return res.get("data", {}).get(appid, {})
    except Exception:
        pass
    return None


def resolve_and_print_manifests(appid: str) -> None:
    if not appid or not appid.isdigit():
        error("Invalid AppID.")
        return

    info(f"Retrieving app info for {appid}...")
    app_info = fetch_raw_app_info(appid)
    if not app_info:
        error(f"Failed to retrieve data for AppID {appid}.")
        return

    game_name = app_info.get("common", {}).get("name") or app_info.get("name") or f"App {appid}"
    get_app_details(appid)  # Cache details

    depots = app_info.get("depots", {})
    manifest_lines = []

    def process_depots_dict(depots_dict: dict, label: str):
        for dep_id, dep_data in depots_dict.items():
            if not dep_id.isdigit() or not isinstance(dep_data, dict):
                continue
            manifests = dep_data.get("manifests", {})
            public_manifest = manifests.get("public", {})
            if isinstance(public_manifest, dict) and "gid" in public_manifest:
                gid = public_manifest["gid"]
                dep_name = dep_data.get("name")
                oslist = dep_data.get("config", {}).get("oslist", "")

                dlc_appid = dep_data.get("dlcappid")
                dep_label = label
                if dlc_appid:
                    dlc_name = get_formatted_name(str(dlc_appid))
                    if dlc_name:
                        dep_label = dlc_name
                    else:
                        dep_label = f"[DLC] App {dlc_appid} / {label}"

                comment = f"{dep_label}"
                if dep_name:
                    comment += f" - {dep_name}"
                else:
                    comment += f" - Depot {dep_id}"
                if oslist:
                    comment += f" ({oslist})"
                manifest_lines.append(f"  {dep_id}: {gid} # {comment}")

    process_depots_dict(depots, game_name)

    dlc_raw = app_info.get("extended", {}).get("listofdlc")
    if dlc_raw:
        dlc_ids = [d.strip() for d in str(dlc_raw).split(",") if d.strip()]
        if dlc_ids:
            info(f"Found {len(dlc_ids)} DLC(s) for this app. Fetching DLC depots...")
            with ThreadPoolExecutor(max_workers=8) as ex:
                futures = {ex.submit(get_app_details, aid): aid for aid in dlc_ids}
                for f in as_completed(futures):
                    pass

            for dlc_id in sorted(dlc_ids, key=int):
                dlc_name, _, _ = get_app_details(dlc_id)
                if not dlc_name:
                    continue
                dlc_app_info = fetch_raw_app_info(dlc_id)
                if dlc_app_info:
                    dlc_depots = dlc_app_info.get("depots", {})
                    process_depots_dict(dlc_depots, get_formatted_name(dlc_id) or f"[DLC] {dlc_name} / {game_name}")

    print()
    print(f"{BOLD}{'─'*60}{RESET}")
    print(f"{BOLD}ManifestIds mapping for {game_name} (AppID {appid}):{RESET}")
    print(f"{BOLD}{'─'*60}{RESET}")
    print("ManifestIds:")
    if manifest_lines:
        for line in manifest_lines:
            print(line)
    else:
        print("  # No public manifests or depots found.")
    print(f"{BOLD}{'─'*60}{RESET}")
    print()


# ──────────────────────────────────────────────────────────────
# Config validator
# ──────────────────────────────────────────────────────────────

def validate_config(config_path: Path, key_types: dict) -> list:
    issues = []
    text   = config_path.read_text(encoding="utf-8")
    lines  = text.splitlines()

    for lineno, line in enumerate(lines, 1):
        if line != line.rstrip():
            issues.append(f"Line {lineno}: trailing whitespace")
        # Only a real inline comment, not a commented-out example ("#  - 12345")
        # and not a '#' inside a value. A "multiple spaces" complaint here used
        # to fire on every comment block and example line, so the check reported
        # issues on healthy configs and "Repair" never showed as optional.
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        m = re.search(r"[ \t]#", stripped)
        if m and m.start() > 0:
            before = stripped[: m.start()]
            if before.endswith(" ") or before.endswith("\t"):
                issues.append(f"Line {lineno}: multiple spaces before inline comment")

    reader = SimpleYAMLReader(key_types, lenient=True)
    try:
        data = reader.parse(text)
    except Exception as exc:
        issues.append(f"Parse error: {exc}")
        return issues

    for key in data:
        if key_types and key not in key_types and key != IDLE_STATUS_KEY and key not in KNOWN_PLUGIN_KEYS:
            issues.append(f"Key '{key}' not found in current upstream template (may have been removed)")

    return issues


# ──────────────────────────────────────────────────────────────
# Config merger
# ──────────────────────────────────────────────────────────────

def _render_list(items: list, indent: str = "  ") -> str:
    return "\n".join(f"{indent}- {e.val if isinstance(e, ConfigEntry) else str(e)}" for e in dedup_list(items))


def _render_map(mapping: dict, parent_key: str, indent: str = "  ") -> str:
    out = []
    for k, v in dedup_map(mapping).items():
        if isinstance(v, list):
            out.append(f"{indent}{k}:")
            for sub in v:
                sub_val = sub.val if isinstance(sub, ConfigEntry) else str(sub)
                out.append(f"{indent}  - {sub_val}")
        elif isinstance(v, ConfigEntry):
            out.append(f"{indent}{k}: {v.val}")
        elif isinstance(v, dict) and v:
            out.append(f"{indent}{k}:")
            out.append(_render_map(v, parent_key, indent + "  "))
        elif v is not None:
            out.append(f"{indent}{k}: {v}")
    return "\n".join(out)


def _render_submap(submap: dict, indent: str = "  ") -> str:
    out = []
    for k, v in submap.items():
        val_str = v.val if isinstance(v, ConfigEntry) else str(v)
        out.append(f"{indent}{k}: {val_str}")
    return "\n".join(out)


def _render_block_with_template_notes(lines: list, start: int, end: int, mapping: dict, parent_key: str) -> str:
    """Render ``mapping`` as a block, keeping the template's comments.

    Comments are documentation for the user, so they belong to the rendered
    section even when the template only carried an inline ``{}`` header. The
    template's own indented entries are dropped: the user's data replaces them.
    """
    out: list = []
    i = start
    while i < end:
        line = lines[i]
        if line.strip().startswith("#"):
            out.append(line.rstrip())
            i += 1
            continue
        if line.startswith(" ") or line.startswith("\t") or not line.strip():
            i += 1
            continue
        break
    rendered = _render_map(mapping, parent_key)
    if rendered:
        out.append(rendered)
        return "\n".join(out)
    # A comment-only body would parse as null and lose the user's entries, so
    # the data always wins over the notes describing it.
    return rendered


def merge_config(template_yaml: str, user_data: dict, key_types: dict) -> str:
    out_lines = []
    lines = template_yaml.splitlines()
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped or stripped.startswith("#"):
            out_lines.append(line.rstrip())
            i += 1
            continue

        m = re.match(r'^([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)', line)
        if not m:
            out_lines.append(line.rstrip())
            i += 1
            continue

        key   = m.group(1)
        value = m.group(2).strip()
        ktype = key_types.get(key, TYPE_UNKNOWN)

        # An inline ``{}`` / ``[]`` is how the upstream template marks an empty
        # container; keep the user's entries and render them as a block instead of
        # echoing the empty shape over them.
        u_val = user_data.get(key)
        if not u_val and (key not in user_data or _is_inline_empty_container(value)):
            # Nothing for this key yet: keep the template's own (possibly
            # commented) body so the repair does not delete its documentation.
            out_lines.append(line.rstrip())
            i += 1
            while i < n and (lines[i].startswith("  ") or not lines[i].strip()):
                out_lines.append(lines[i].rstrip())
                i += 1
            continue

        if _is_inline_empty_container(value) and u_val:
            skip_to = i + 1
            while skip_to < n and (lines[skip_to].startswith("  ") or not lines[skip_to].strip()):
                skip_to += 1
            if isinstance(u_val, list):
                out_lines.append(f"{key}:")
                out_lines.append(_render_list(u_val))
                while skip_to < n and (lines[skip_to].startswith("  ") or not lines[skip_to].strip()):
                    skip_to += 1
            elif isinstance(u_val, dict):
                out_lines.append(f"{key}:")
                out_lines.append(_render_block_with_template_notes(lines, skip_to, n, u_val, key))
                while skip_to < n and (lines[skip_to].startswith("  ") or not lines[skip_to].strip()):
                    skip_to += 1
            else:
                out_lines.append(f"{key}:")
            i = skip_to
            continue

        if value and not value.startswith("#"):
            user_val = user_data.get(key)
            if isinstance(user_val, str) and user_val:
                uv = user_val.strip()
                mv = re.match(r'^([^#]+?)\s*(#.*)?$', uv)
                if mv:
                    clean_val = mv.group(1).strip()
                    cmt       = mv.group(2)
                    uv = f"{clean_val} {cmt.strip()}" if cmt else clean_val
                out_lines.append(f"{key}: {uv}")
            else:
                out_lines.append(f"{key}: {value}")
            i += 1
            continue

        out_lines.append(f"{key}:")

        i += 1
        while i < n and lines[i].startswith("  "):
            i += 1

        user_val = user_data.get(key)

        if key == IDLE_STATUS_KEY and isinstance(user_val, dict) and user_val:
            out_lines.append(_render_submap(user_val))

        elif ktype == TYPE_LIST or (ktype == TYPE_UNKNOWN and isinstance(user_val, list)):
            if isinstance(user_val, list) and user_val:
                out_lines.append(_render_list(user_val))

        elif ktype in (TYPE_UNKNOWN, TYPE_SUBMAP) and isinstance(user_val, dict):
            if user_val:
                out_lines.append(_render_map(user_val, key))

        elif ktype in (TYPE_MAP, TYPE_MAP_OF_LISTS):
            if isinstance(user_val, dict) and user_val:
                out_lines.append(_render_map(user_val, key))

    # Append any known plugin keys present in user_data that are not in the template
    seen_template_keys = set()
    for l in lines:
        km = re.match(r'^([A-Za-z][A-Za-z0-9_]*)\s*:', l)
        if km:
            seen_template_keys.add(km.group(1))

    for pkey, pktype in KNOWN_PLUGIN_KEYS.items():
        if pkey in user_data and pkey not in seen_template_keys:
            u_val = user_data[pkey]
            if u_val:
                out_lines.append("")
                out_lines.append(f"{pkey}:")
                if pktype == TYPE_LIST or isinstance(u_val, list):
                    out_lines.append(_render_list(u_val))
                elif pktype in (TYPE_MAP, TYPE_MAP_OF_LISTS) or isinstance(u_val, dict):
                    out_lines.append(_render_map(u_val, pkey))

    return "\n".join(out_lines) + "\n"


# ──────────────────────────────────────────────────────────────
# Backup helpers
# ──────────────────────────────────────────────────────────────

def make_backup_with_rotation(config_path: Path) -> Path:
    """Snapshot ``config_path`` to ``.bak``, ``.bak2`` or ``.bak3``.

    Rotation is capped: once the three slots are used the oldest snapshot is
    replaced, so a repeatedly repaired config cannot fill the directory with
    backups.
    """
    slots = [config_path.with_name(f"{config_path.name}.bak")]
    slots += [config_path.with_name(f"{config_path.name}.bak{i}") for i in range(2, _MAX_BACKUPS + 1)]

    for slot in slots:
        if not slot.exists():
            shutil.copy2(config_path, slot)
            return slot

    # All slots taken: recycle the oldest one.
    oldest = min(slots, key=lambda p: p.stat().st_mtime)
    shutil.copy2(config_path, oldest)
    return oldest


def get_latest_backup_path(config_path: Path) -> Optional[Path]:
    parent = config_path.parent
    name = config_path.name
    backups = []
    
    bak_base = parent / (name + ".bak")
    if bak_base.exists():
        backups.append(bak_base)
        
    for p in parent.glob(name + ".bak*"):
        if p.exists() and p != bak_base:
            backups.append(p)
            
    if not backups:
        return None
        
    backups.sort(key=lambda x: x.stat().st_mtime, reverse=True)
    return backups[0]


def restore_latest_backup(config_path: Path) -> tuple[bool, str, Optional[Path]]:
    try:
        bak_path = get_latest_backup_path(config_path)
        if not bak_path:
            return False, "No backup file found to restore.", None

        # Overwrite the file in place rather than shutil.copy2: copy2 creates a
        # new inode, and SLSsteam's watcher follows the old one, so the running
        # plugin would keep reading the file it already had open.
        from utils.yaml.core import _atomic_write

        content = bak_path.read_text(encoding="utf-8", errors="replace")
        if not _atomic_write(config_path, content):
            return False, f"Backup {bak_path.name} could not be restored: it does not parse as YAML.", bak_path
        return True, f"Successfully restored config from backup:\n{bak_path.name}", bak_path
    except Exception as e:
        return False, f"Failed to restore backup: {e}", None


# ──────────────────────────────────────────────────────────────
# GUI integration API
# ──────────────────────────────────────────────────────────────

def run_boot_config_check() -> None:
    global boot_status, boot_issues
    if boot_status is not None and boot_status != "checking":
        return

    boot_status = "checking"
    try:
        config_path = DEFAULT_CONFIG_PATH
        if not config_path.exists():
            boot_status = "no_config"
            return

        new_keys = set()
        removed_keys = set()
        issues = []
        try:
            raw_hpp = get_boot_template()
            key_types = infer_key_types(raw_hpp)
            template_yaml = extract_template_yaml(raw_hpp)
            if not template_yaml:
                raise ValueError("Template syntax changed.")

            config_text = config_path.read_text(encoding="utf-8")
            reader = SimpleYAMLReader(key_types, lenient=True)
            old_data = reader.parse(config_text)
            
            tmpl_reader = SimpleYAMLReader(key_types, lenient=False)
            template_data = tmpl_reader.parse(template_yaml)

            issues = validate_config(config_path, key_types)
            new_keys = set(template_data) - set(old_data)
            removed_keys = set(old_data) - set(template_data) - set(KNOWN_PLUGIN_KEYS.keys())
        except Exception as net_err:
            boot_issues = [f"[Network] Could not fetch template: {net_err}"]
            issues = validate_config(config_path, {})
            if issues:
                boot_status = "needs_fix"
                boot_issues = issues[:]
            else:
                boot_status = "optimal"
            return

        if issues or new_keys or removed_keys:
            boot_status = "needs_fix"
            boot_issues = issues[:]
            if new_keys:
                boot_issues.append(f"Missing {len(new_keys)} upstream default key(s).")
            unreported_removed = [
                k for k in sorted(removed_keys)
                if not any(f"'{k}'" in iss for iss in issues)
            ]
            if unreported_removed:
                boot_issues.append(
                    f"No longer in upstream key list ({len(unreported_removed)}): {', '.join(unreported_removed)}"
                )
        else:
            boot_status = "optimal"
    except Exception as e:
        boot_status = "failed"


def check_config_status(config_path: Optional[Path] = None, online: bool = True) -> Tuple[bool, str, List[str]]:
    """Check config health against local rules and upstream template.

    Returns:
        (needs_repair, summary_message, details_list)
    """
    t0 = time.time()
    if config_path is None:
        try:
            from utils.yaml_config_manager import get_user_config_path
            config_path = get_user_config_path()
        except Exception:
            config_path = DEFAULT_CONFIG_PATH

    logger.info(f"Checking SLSsteam config status (path: {config_path}, online: {online})...")

    if not config_path.exists():
        logger.warning(f"Config file not found at {config_path}")
        return False, f"Config file not found at {config_path}", [f"File does not exist: {config_path}"]

    try:
        config_text = config_path.read_text(encoding="utf-8")
    except Exception as e:
        logger.error(f"Failed to read config file {config_path}: {e}")
        return True, f"Failed to read config: {e}", [str(e)]

    raw_hpp = ""
    template_yaml = ""
    key_types = {}

    if online:
        try:
            logger.debug(f"Fetching upstream template from {TEMPLATE_SOURCE_URL} (timeout {TEMPLATE_TIMEOUT}s)...")
            raw_hpp = _fetch_url(TEMPLATE_SOURCE_URL, TEMPLATE_TIMEOUT)
            key_types = infer_key_types(raw_hpp)
            template_yaml = extract_template_yaml(raw_hpp)
            if not template_yaml:
                raise ValueError("Could not extract default config from upstream template.")
            logger.debug(f"Upstream template fetched successfully ({len(template_yaml)} chars, {len(key_types)} key types inferred).")
        except Exception as e:
            logger.warning(f"Network fetch failed for upstream template: {e}")
            local_fallback = get_bundled_or_cached_template()
            if local_fallback:
                logger.info("[AssFixer] Upstream template fetch failed, using local cached/bundled template.")
                template_yaml = local_fallback
                key_types = infer_key_types(template_yaml)
            else:
                return True, f"Network check failed: {e}", [f"Could not fetch template from {TEMPLATE_SOURCE_URL}: {e}"]
    else:
        # Fallback to local template if offline
        local_fallback = get_bundled_or_cached_template()
        if local_fallback:
            template_yaml = local_fallback
            key_types = infer_key_types(template_yaml)
            logger.debug("[AssFixer] Using local cached/bundled template for offline config check.")

    reader = SimpleYAMLReader(key_types, lenient=True)
    try:
        old_data = reader.parse(config_text)
    except Exception as parse_err:
        logger.warning(f"Config YAML parse error: {parse_err}")
        return True, "Config has syntax/parse errors", [f"Parse error: {parse_err}"]

    issues = validate_config(config_path, key_types)
    new_keys = set()
    removed_keys = set()
    if template_yaml:
        try:
            tmpl_reader = SimpleYAMLReader(key_types, lenient=False)
            template_data = tmpl_reader.parse(template_yaml)
            new_keys = set(template_data) - set(old_data)
            removed_keys = set(old_data) - set(template_data) - set(KNOWN_PLUGIN_KEYS.keys())
        except Exception:
            pass

    details = []
    if new_keys:
        details.append(f"Missing {len(new_keys)} upstream default setting(s): {', '.join(sorted(new_keys))}")
    unreported_removed = [
        k for k in sorted(removed_keys)
        if not any(f"'{k}'" in iss for iss in issues)
    ]
    if unreported_removed:
        still_mentioned = any(k in template_yaml for k in unreported_removed)
        label = (
            "No longer in upstream key list"
            if still_mentioned
            else "Removed/deprecated upstream setting(s) still present"
        )
        details.append(f"{label} ({len(unreported_removed)}): {', '.join(unreported_removed)}")
    if issues:
        details.extend(issues)

    elapsed = time.time() - t0
    if details:
        summary = f"Issues detected ({len(details)} item{'s' if len(details) != 1 else ''})"
        if (new_keys or removed_keys) and not issues:
            if new_keys and removed_keys:
                summary = f"{len(new_keys)} new, {len(removed_keys)} removed upstream setting(s)"
            elif new_keys:
                summary = f"{len(new_keys)} new upstream setting{'s' if len(new_keys) != 1 else ''} available"
            else:
                summary = f"{len(removed_keys)} removed upstream setting{'s' if len(removed_keys) != 1 else ''} detected"
        logger.info(f"Config check completed in {elapsed:.2f}s: {summary} ({details})")
        return True, summary, details
    else:
        logger.info(f"Config check completed in {elapsed:.2f}s: Config is up to date and healthy.")
        return False, "Config is up to date and healthy!", []


def repair_and_sync_config(
    config_path: Optional[Path] = None,
    online: bool = True,
    template_url: str = TEMPLATE_SOURCE_URL,
) -> Tuple[bool, str, Optional[Path]]:
    """Repair and synchronize config with upstream template in-place.

    ``template_url`` was previously referenced inside the ``online`` branch but
    was not a parameter, so the lookup raised NameError. The bare
    ``except Exception: pass`` around that block swallowed it, which meant the
    "fetch the current template from upstream" path never actually ran and it
    silently fell through to the bundled local template every time. Settings ->
    Health -> Repair, the training-wheels dialog and the Asshead migration all
    take this path.
    """
    if config_path is None:
        try:
            from utils.yaml_config_manager import get_user_config_path
            config_path = get_user_config_path()
        except Exception:
            config_path = DEFAULT_CONFIG_PATH

    if not config_path.exists():
        return False, f"Config file not found at {config_path}", None

    try:
        raw_hpp = ""
        template_yaml = ""
        key_types = {}

        if online:
            try:
                raw_hpp = _fetch_url(template_url, TEMPLATE_TIMEOUT)
                key_types = infer_key_types(raw_hpp)
                template_yaml = extract_template_yaml(raw_hpp)
            except Exception:
                pass

        if not template_yaml:
            from utils.helpers import get_base_path
            local_tmpl_path = get_base_path() / "SLSsteam" / "res" / "config.yaml"
            if not local_tmpl_path.exists():
                local_tmpl_path = Path(__file__).resolve().parent.parent.parent / "SLSsteam" / "config.yaml"
            if local_tmpl_path.exists():
                template_yaml = local_tmpl_path.read_text(encoding="utf-8")
            else:
                template_yaml = get_bundled_or_cached_template() or ""

        if not template_yaml:
            return False, "Could not obtain a valid SLSsteam template.", None

        if not key_types:
            key_types = infer_key_types(raw_hpp) if raw_hpp else {}

        config_text = config_path.read_text(encoding="utf-8")
        reader = SimpleYAMLReader(key_types, lenient=True)
        old_data = reader.parse(config_text)

        tmpl_reader = SimpleYAMLReader(key_types, lenient=False)
        template_data = tmpl_reader.parse(template_yaml)

        issues = validate_config(config_path, key_types)
        new_keys = set(template_data) - set(old_data)
        removed_keys = set(old_data) - set(template_data) - set(KNOWN_PLUGIN_KEYS.keys())

        # Merge
        merged = merge_config(template_yaml, old_data, key_types)
        bak_path = make_backup_with_rotation(config_path)

        # Same writer ASSella uses everywhere else: in place (same inode, so
        # SLSsteam's file watcher sees one change and never an empty file),
        # fsync'd, 0600, and refused outright if the merge is not valid YAML.
        # The previous open(..., "w") truncated the file first, so the watcher
        # could reload a half-written config.
        from utils.yaml.core import _atomic_write

        if not _atomic_write(config_path, merged):
            return False, "Repaired config did not validate; the existing file was left untouched.", bak_path

        # Ensure ASSella prerequisites (API: yes, LogLevels: 0x2)
        try:
            from utils.yaml_config_manager import ensure_slssteam_prerequisites
            ensure_slssteam_prerequisites(config_path)
        except Exception:
            pass

        msg = "Successfully repaired and synchronized config.yaml."
        if new_keys:
            msg += f" Added {len(new_keys)} new key(s)."
        if removed_keys:
            msg += f" Removed {len(removed_keys)} obsolete key(s): {', '.join(sorted(removed_keys))}."
        if issues:
            msg += f" Fixed {len(issues)} issue(s)."

        return True, msg, bak_path
    except Exception as e:
        return False, f"Repair failed: {e}", None


def restore_config_backup(config_path: Optional[Path] = None) -> Tuple[bool, str, Optional[Path]]:
    """Restore latest backup for config.yaml."""
    if config_path is None:
        try:
            from utils.yaml_config_manager import get_user_config_path
            config_path = get_user_config_path()
        except Exception:
            config_path = DEFAULT_CONFIG_PATH
    return restore_latest_backup(config_path)


def has_config_backup(config_path: Optional[Path] = None) -> bool:
    """Check if a .bak backup exists for config.yaml."""
    if config_path is None:
        try:
            from utils.yaml_config_manager import get_user_config_path
            config_path = get_user_config_path()
        except Exception:
            config_path = DEFAULT_CONFIG_PATH
    return get_latest_backup_path(config_path) is not None


def run_asshead_migration(config_path: Path, template_url: str = TEMPLATE_SOURCE_URL) -> tuple[bool, str, Optional[Path]]:
    # template_url used to be accepted and then dropped on the floor.
    return repair_and_sync_config(config_path, online=True, template_url=template_url)


# ──────────────────────────────────────────────────────────────
# CLI entry point
# ──────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=textwrap.dedent("""\
            SLSsteam config.yaml cleanup & update tool
            ==========================================
            Fetches the latest upstream template and carries over all your
            personal values into the new structure, fixing formatting issues
            and adding any new keys with their default values.

            Key types are inferred automatically from the template — no manual
            updates needed when the SLSsteam developer adds or removes keys.
        """),
        epilog=textwrap.dedent("""\
            Examples:
              Preview the result without writing:
                python3 assfixer.py --dry-run

              Update in place (auto-backup created):
                python3 assfixer.py

              Write to a different output file:
                python3 assfixer.py --output /tmp/config_new.yaml

              Skip outbound name lookups:
                python3 assfixer.py --no-resolve-names

              Query manifest/depot mapping for AppID 480:
                python3 assfixer.py --manifests 480
        """),
    )
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG_PATH,
        help=f"Path to config.yaml (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--output", type=Path, default=None,
        help="Output path (default: overwrites --config after backup)",
    )
    parser.add_argument("--dry-run",           action="store_true",
                        help="Print merged config to stdout, don't write to disk")
    parser.add_argument("--no-backup",         action="store_true",
                        help="Skip creating a .bak backup before writing")
    parser.add_argument("--validate-only",     action="store_true",
                        help="Only check for errors, don't merge or write")
    parser.add_argument("--no-resolve-names",  action="store_true",
                        help="Skip outbound SteamCMD API calls for game name resolution")
    parser.add_argument(
        "--template-url", default=TEMPLATE_SOURCE_URL,
        help="Override the GitHub URL for the default config template",
    )
    parser.add_argument(
        "--manifests", "-m", type=str, default=None,
        help="Query SteamCMD API for an AppID's depot manifests, and print them as a YAML snippet"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")

    args = parser.parse_args()

    if args.manifests:
        resolve_and_print_manifests(args.manifests)
        return

    interactive = (
        args.config        == DEFAULT_CONFIG_PATH
        and args.output    is None
        and not args.dry_run
        and not args.no_backup
        and not args.validate_only
        and not args.no_resolve_names
        and args.template_url == TEMPLATE_SOURCE_URL
        and args.manifests    is None
    )

    print()
    print(f"{BOLD}{'='*60}{RESET}")
    print(f"{BOLD}   SLSsteam Config Cleanup & Update Tool  v{VERSION}{RESET}")
    print(f"{BOLD}{'='*60}{RESET}")
    print()

    config_path: Path = args.config
    choice            = 1

    if interactive:
        print("Please select an option:")
        print("  1) Clean & Update Config")
        print("  2) Restore Backup  (from config.bak)")
        print("  3) Apply Steam Deck Recommended Settings")
        print("  4) Resolve Manifests/Depots for a Game")
        while True:
            try:
                user_choice = input("Enter choice (1-4, default: 1): ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nCancelled.")
                sys.exit(0)
            if not user_choice:
                choice = 1
                break
            if user_choice in ("1", "2", "3", "4"):
                choice = int(user_choice)
                break
            print("Invalid choice. Please enter 1, 2, 3, or 4.")
        print()

    # ── Option 2: Restore backup ─────────────────────────────────
    if interactive and choice == 2:
        print(f"Default config location: {DEFAULT_CONFIG_PATH}")
        while True:
            try:
                user_input = input("Enter path to config.yaml (press Enter for default): ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nCancelled.")
                sys.exit(0)
            config_path = (
                Path(user_input).expanduser().resolve() if user_input else DEFAULT_CONFIG_PATH
            )
            bak_path = config_path.with_name(config_path.name + ".bak")
            if bak_path.exists():
                break
            error(f"Backup file not found: {bak_path}. Please try again.")
            print()

        info(f"Restoring {bak_path} → {config_path} …")
        try:
            shutil.copy2(bak_path, config_path)
            ok("Backup successfully restored.")
        except Exception as exc:
            error(f"Failed to restore backup: {exc}")
            sys.exit(1)
        print()
        return

    # ── Option 4: Resolve Manifests/Depots for a Game ────────────
    if interactive and choice == 4:
        try:
            appid_input = input("Enter Steam AppID: ").strip()
            if appid_input:
                resolve_and_print_manifests(appid_input)
            else:
                error("No AppID provided.")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")
        print()
        return

    # ── Resolve config path ───────────────────────────────────────
    if interactive:
        print(f"Default config location: {DEFAULT_CONFIG_PATH}")
        while True:
            try:
                user_input = input("Enter path to config.yaml (press Enter for default): ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nCancelled.")
                sys.exit(0)
            config_path = (
                Path(user_input).expanduser().resolve() if user_input else DEFAULT_CONFIG_PATH
            )
            if config_path.exists():
                break
            error(f"Config file not found: {config_path}. Please try again.")
            print()
    else:
        if not config_path.exists():
            error(f"Config file not found: {config_path}")
            error("Make sure SLSsteam has been run at least once.")
            sys.exit(1)

    info(f"Config file: {config_path}")
    print()

    # ── Fetch template and infer key types ───────────────────────
    print(f"{BOLD}[0/4] Fetching and analysing upstream template…{RESET}")
    try:
        raw_hpp = _fetch_url(args.template_url, TEMPLATE_TIMEOUT)
    except Exception as exc:
        error(f"Failed to fetch template: {exc}")
        sys.exit(1)

    key_types = infer_key_types(raw_hpp)

    template_yaml = extract_template_yaml(raw_hpp)
    if not template_yaml:
        error("Could not find YAML template in the downloaded template file.")
        sys.exit(1)

    ok(f"  Discovered {len(key_types)} top-level key(s) in upstream template.")
    unknown = [k for k, t in key_types.items() if t == TYPE_UNKNOWN]
    if unknown:
        info(f"  Keys with auto-detected type (from your config): {', '.join(unknown)}")
    print()

    # ── 1. Validate ──────────────────────────────────────────────
    print(f"{BOLD}[1/4] Validating existing config…{RESET}")
    issues = validate_config(config_path, key_types)
    if issues:
        print(f"  Found {len(issues)} issue(s):")
        for issue in issues:
            warn(f"  {issue}")
    else:
        ok("  No formatting issues detected.")

    if args.validate_only:
        print()
        if issues:
            print(f"{YELLOW}Validation complete — {len(issues)} issue(s) found.{RESET}")
            print("Run without --validate-only to auto-fix and update.")
        else:
            print(f"{GREEN}Validation complete — config looks good!{RESET}")
        return
    print()

    # ── 2. Parse old config ──────────────────────────────────────
    print(f"{BOLD}[2/4] Parsing existing config…{RESET}")
    config_text = config_path.read_text(encoding="utf-8")
    reader      = SimpleYAMLReader(key_types)
    old_data    = reader.parse(config_text)

    for section, val in old_data.items():
        if val is None:
            ok(f"  {section}: (empty)")
        elif isinstance(val, str):
            ok(f"  {section}: {val}")
        elif isinstance(val, (list, dict)):
            ok(f"  {section}: {len(val)} entries")

    if not args.no_resolve_names:
        resolve_missing_names(old_data)
    print()

    # ── 2.5 Steam Deck preset ────────────────────────────────────
    if interactive and choice == 3:
        info("Applying Steam Deck recommended overrides:")
        overrides = {
            "SafeMode":        "yes",
            "Notifications":   "yes",
            "LogLevel":        "2",
            "ExtendedLogging": "no",
        }
        for k, v in overrides.items():
            info(f"  {k}: {v}")
            old_data[k] = v
        print()

    # ── 3. Compare ───────────────────────────────────────────────
    print(f"{BOLD}[3/4] Comparing with upstream template…{RESET}")
    template_data = reader.parse(template_yaml)
    new_keys      = set(template_data) - set(old_data)
    removed_keys  = set(old_data)      - set(template_data)
    if new_keys:
        info(f"  New upstream key(s) — using defaults: {', '.join(sorted(new_keys))}")
    if removed_keys:
        warn(f"  Key(s) not in template (dropped): {', '.join(sorted(removed_keys))}")
    if not new_keys and not removed_keys:
        ok("  Your config is in sync with the upstream template.")
    print()

    # ── 4. Merge ─────────────────────────────────────────────────
    print(f"{BOLD}[4/4] Merging your values into new template…{RESET}")
    merged = merge_config(template_yaml, old_data, key_types)

    for key in key_types:
        old_val = old_data.get(key)
        if isinstance(old_val, dict):
            before, after = len(old_val), len(dedup_map(old_val))
        elif isinstance(old_val, list):
            before, after = len(old_val), len(dedup_list(old_val))
        else:
            continue
        if before != after:
            info(f"  {key}: deduplicated {before} → {after} entries")

    ok("  Merge complete.")
    print()

    # ── Output ───────────────────────────────────────────────────
    if args.dry_run:
        print(f"{BOLD}{'─'*60}{RESET}")
        print(f"{BOLD}DRY RUN — merged config (not written to disk):{RESET}")
        print(f"{BOLD}{'─'*60}{RESET}")
        print(merged)
        return

    out_path: Path = args.output or config_path

    if out_path == config_path and merged == config_text:
        ok("No changes detected. Config is already optimal!")
        print()
        return

    if not args.no_backup:
        bak_path = make_backup_with_rotation(config_path)
        ok(f"Backup created: {bak_path}")

    from utils.yaml.core import _atomic_write

    if out_path == config_path:
        # In place: same inode, so SLSsteam's watcher picks the change up.
        if not _atomic_write(out_path, merged):
            error("Merged config did not validate; nothing was written.")
            return
    else:
        out_path.write_text(merged, encoding="utf-8")
    ok(f"Config written:  {out_path}")
    print()

    if issues:
        print(f"{YELLOW}Fixed {len(issues)} formatting issue(s) from your old config.{RESET}")
    if new_keys:
        print(f"{CYAN}Added {len(new_keys)} new upstream key(s) with defaults.{RESET}")
    if removed_keys:
        print(f"{YELLOW}Dropped {len(removed_keys)} key(s) no longer in template.{RESET}")

    print()
    print(f"{GREEN}{BOLD}Done! Your config.yaml has been cleaned up and updated.{RESET}")
    print()


if __name__ == "__main__":
    main()
