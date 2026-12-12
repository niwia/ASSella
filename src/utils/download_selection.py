#!/usr/bin/env python3
"""Single owner for download-selection snapshot merge + accepted apply.

Pure functions only: no Qt, no I/O, no settings/GUI writes, no logging
of raw values (error messages are fixed strings and never echo IDs,
URLs, or credentials that may appear in carrier payloads).

Vocabulary
----------
A *carrier* is one partial source dict (e.g. a library payload, an
install intent, a live game record). ``build_selection_snapshot``
merges carriers given low-to-high priority into one canonical snapshot
with EXACTLY these keys::

    {'branch': str, 'build_id': str | None, 'targets': dict[str, str],
     'require_proxy': bool, 'pinned': bool}

Merge rules (the contract consumers must not reimplement):

* **Branch** — the highest-priority carrier carrying a non-blank
  ``branch`` string wins; otherwise ``'public'``. A carrier whose
  explicit branch differs from the chosen branch is *incompatible*:
  its targets, build candidate, and pin are excluded so a foreign
  branch can never contaminate the chosen one. Carriers with no (or a
  blank) branch are unspecified and always compatible. ``require_proxy``
  is the one exception: it ORs across **all** carriers regardless of
  branch, because a required route must never be weakened by choosing
  a branch.
* **Build qualification** — sources are qualified by build identity
  too, not branch alone (otherwise an old job's GIDs get laundered
  under a new build). The chosen build is the highest explicit
  compatible (branch-matched) candidate; a carrier whose explicit
  build differs from it — including an explicit *unknown* build when
  the chosen build is known, or a known build when the chosen build
  is explicit-unknown — is excluded from targets and pin. A carrier
  with NO explicit build field is unspecified and remains
  partial-compatible (its targets may join the chosen build's union);
  an explicit-unknown carrier matches only a chosen unknown build.
* **Targets** — merged per depot with GLOBAL field priority
  ``manifests`` < ``_live_gids`` < ``manifest_overrides`` (field order
  beats carrier order: an approved override in a low carrier still
  wins over ``manifests`` in a high carrier). Within one field, the
  higher-priority carrier wins per depot. Depot keys and GIDs are
  normalized with :func:`positive_uint64_id`. Entries with a
  ``None``/blank GID are unknown and skipped; a malformed non-empty
  GID (or depot key) raises a credential-safe ``ValueError``.
* **Build identity** — from compatible carriers only, the highest
  carrier with an explicit build candidate wins. Within one carrier a
  ``pinned_build_id`` counts only when that carrier itself is pinned,
  and then takes precedence over its ``buildid``; otherwise
  ``buildid`` is the candidate. An explicit candidate that is
  invalid/unknown yields ``build_id=None`` and does NOT fall back to
  an older carrier's known build (explicit unknown stays unknown).
* **Pinned** — the highest compatible carrier with an explicit
  ``pin_build``/``_pin_build`` value wins (explicit ``False`` beats an
  older ``True``). Within one carrier the canonical ``pin_build``
  present-and-not-``None`` wins over legacy ``_pin_build`` (mirroring
  ``omega_resume._intent_pin_value``); both ``None`` means no explicit
  pin from that carrier. Pin choice is independent of build identity:
  a known build is stamped by apply whether pinned or not.
* **Required proxy** — ``require_proxy`` is the OR of every carrier's
  ``require_proxy``/``_require_proxy``; once required, always required.

* **Accepted record** — :func:`apply_accepted_selection` stores the
  frozen snapshot under the private ``_accepted_selection`` job key
  (plus an exact ``selected_depots_list``). When
  :func:`build_selection_snapshot` sees such a record on any carrier,
  it validates the highest-priority one (effective require = OR
  across job carriers + record) and merges it as a virtual highest
  carrier converted to ordinary job fields, so its branch/build/pin/
  targets stay authoritative against later reparsing: foreign-build
  reparsed carriers are excluded, same-identity eligible local
  targets may still join, and accepted targets win their depots. An
  invalid record raises — never a silent ordinary fallback.

``freeze_accepted_selection`` is the authoritative gate applied to a
chosen selection before any job payload is stamped: it validates and
copies every target, and refuses unknown build identity for pinned
selections (always) and for proxy-required selections with non-empty
targets — i.e. an actual file job (an old installed build must never
be stamped under new targets). A proxy-required selection with EMPTY
targets is a local entitlement-only config with no download, so
unknown content identity must not disable it. ``apply_accepted_selection`` then writes
the frozen selection onto a copy of a job dict. Optional per-carrier
branch spellings outside the canonical keys are the callers' concern:
callers forward local branch data in their own payloads separately.
"""

from collections.abc import Mapping

__all__ = [
    "positive_uint64_id",
    "build_selection_snapshot",
    "freeze_accepted_selection",
    "apply_accepted_selection",
]

_MAX_UINT64 = (1 << 64) - 1
_DIGITS = frozenset("0123456789")

# Fixed, credential-safe error reasons. Never interpolate raw input
# values (IDs, URLs, proxy credentials) into these messages.
_INVALID_TARGET = "invalid depot target in download selection"
_PINNED_NEEDS_BUILD = "pinned download selection requires a known build_id"
_REQUIRED_NEEDS_BUILD = "required download selection requires a known build_id"
_INVALID_SELECTION = "invalid accepted download selection"

# Target fields in ascending priority order (global, across carriers).
_TARGET_FIELDS = ("manifests", "_live_gids", "manifest_overrides")

_SELECTION_KEYS = ("branch", "build_id", "targets", "require_proxy", "pinned")


def positive_uint64_id(value):
    """Return ``value`` as a canonical decimal string, or ``None``.

    Accepts non-bool ints and ASCII decimal strings (surrounding
    whitespace and leading zeros are normalized away) in
    ``1 .. 2**64 - 1``. Rejects bools, zero, negatives, floats,
    non-decimal strings, and overflow.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if 0 < value <= _MAX_UINT64 else None
    if isinstance(value, str):
        text = value.strip()
        if not text or any(ch not in _DIGITS for ch in text):
            return None
        normalized = text.lstrip("0")
        if not normalized or len(normalized) > 20:
            return None
        number = int(normalized)
        return str(number) if number <= _MAX_UINT64 else None
    return None


def _is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _carrier_branch(carrier):
    """The carrier's explicit branch, or ``None`` when unspecified/blank."""
    branch = carrier.get("branch")
    if isinstance(branch, str) and branch.strip():
        return branch.strip()
    return None


def _explicit_pin(carrier):
    """``(present, value)`` for the carrier's own pin flag.

    Mirrors ``omega_resume._intent_pin_value`` (the existing durable
    owner): canonical ``pin_build`` present and not ``None`` wins
    over the legacy ``_pin_build`` spelling. A ``None`` canonical
    falls back to a non-``None`` internal value; both ``None`` (or
    both absent) means the carrier has NO explicit pin — notably it
    does not count as an explicit False overriding older carriers.
    """
    if "pin_build" in carrier and carrier["pin_build"] is not None:
        return True, bool(carrier["pin_build"])
    if "_pin_build" in carrier and carrier["_pin_build"] is not None:
        return True, bool(carrier["_pin_build"])
    return False, False


def _explicit_build(carrier):
    """``(present, normalized_or_None)`` for a carrier's build candidate.

    A pinned carrier's ``pinned_build_id`` is its candidate (and beats
    its ``buildid``); otherwise ``buildid`` is. A carrier with neither
    (including an unpinned carrier carrying only a stale
    ``pinned_build_id``) has no explicit build identity.
    """
    pin_present, pin_value = _explicit_pin(carrier)
    if pin_present and pin_value and "pinned_build_id" in carrier:
        return True, positive_uint64_id(carrier.get("pinned_build_id"))
    if "buildid" in carrier:
        return True, positive_uint64_id(carrier.get("buildid"))
    return False, None


def _accepted_virtual_carrier(carriers):
    """Validate the highest-priority ``_accepted_selection`` record.

    Returns a virtual highest-priority carrier converted from the
    canonical record, or ``None`` when no carrier carries a record.
    The record is validated through :func:`freeze_accepted_selection`
    against the EFFECTIVE require flag (OR across all job carriers
    plus the record itself, regardless of branch), so a corrupt or
    guard-violating record raises a fixed credential-safe
    ``ValueError`` — there is no silent fallback to ordinary fields.
    """
    record = None
    found = False
    for carrier in carriers:
        if "_accepted_selection" in carrier:
            record = carrier.get("_accepted_selection")
            found = True
    if not found:
        return None
    if not isinstance(record, Mapping) or any(
        key not in record for key in _SELECTION_KEYS
    ):
        raise ValueError(_INVALID_SELECTION)
    effective_require = bool(record.get("require_proxy")) or any(
        bool(c.get("require_proxy")) or bool(c.get("_require_proxy"))
        for c in carriers
    )
    frozen = freeze_accepted_selection(
        branch=record.get("branch"),
        targets=record.get("targets"),
        build_id=record.get("build_id"),
        pinned=record.get("pinned"),
        require_proxy=effective_require,
    )
    virtual = {
        "branch": frozen["branch"],
        "buildid": frozen["build_id"],
        "manifest_overrides": dict(frozen["targets"]),
        "pin_build": frozen["pinned"],
        "_require_proxy": frozen["require_proxy"],
    }
    if frozen["pinned"]:
        virtual["pinned_build_id"] = frozen["build_id"]
    return virtual


def build_selection_snapshot(*carriers):
    """Merge partial carrier dicts (low-to-high priority) into a snapshot.

    Non-mapping carriers are ignored. See the module docstring for the
    branch/target/build/pin/proxy merge rules. Raises a
    credential-safe ``ValueError`` on a malformed non-empty depot
    target GID or depot key.

    If any carrier carries an ``_accepted_selection`` record (written
    by :func:`apply_accepted_selection`), the highest-priority such
    record is validated and appended as a virtual highest-priority
    carrier, making its branch/build/pin/targets authoritative over
    ordinary reparsed fields: a later reparsed carrier with a foreign
    build is excluded by the usual build qualification, while
    same-identity eligible local targets may still join the union and
    the accepted targets win for their depots. An invalid record
    raises — never a silent fallback to ordinary fields.
    """
    dict_carriers = [c for c in carriers if isinstance(c, Mapping)]

    virtual = _accepted_virtual_carrier(dict_carriers)
    merge_carriers = dict_carriers + ([virtual] if virtual is not None else [])

    branch = "public"
    for carrier in merge_carriers:
        carrier_branch = _carrier_branch(carrier)
        if carrier_branch is not None:
            branch = carrier_branch

    compatible = [
        c for c in merge_carriers
        if _carrier_branch(c) is None or _carrier_branch(c) == branch
    ]

    # Chosen build first: highest branch-compatible carrier with an
    # explicit candidate wins (explicit invalid/unknown resolves to
    # None and blocks fallback to older known builds).
    build_id = None
    for carrier in compatible:
        present, normalized = _explicit_build(carrier)
        if present:
            build_id = normalized

    # Build qualification: an explicit-build carrier may contribute
    # targets/pin only when its build matches the chosen build
    # (explicit-unknown matches only a chosen unknown). Carriers
    # with no explicit build field remain partial-compatible.
    eligible = []
    for carrier in compatible:
        present, normalized = _explicit_build(carrier)
        if not present or normalized == build_id:
            eligible.append(carrier)

    targets = {}
    for field in _TARGET_FIELDS:  # global field priority, low -> high
        for carrier in eligible:  # carrier priority within the field
            source = carrier.get(field)
            if not isinstance(source, Mapping):
                continue
            for raw_depot, raw_gid in source.items():
                depot = positive_uint64_id(raw_depot)
                if depot is None:
                    if _is_blank(raw_depot):
                        continue
                    raise ValueError(_INVALID_TARGET)
                if _is_blank(raw_gid):
                    continue  # unknown GID: skipped, never invented
                gid = positive_uint64_id(raw_gid)
                if gid is None:
                    raise ValueError(_INVALID_TARGET)
                targets[depot] = gid

    # Required proxy: OR across ALL carriers, regardless of branch/build.
    require_proxy = any(
        bool(carrier.get("require_proxy")) or bool(carrier.get("_require_proxy"))
        for carrier in merge_carriers
    )

    pinned = False
    for carrier in eligible:
        pin_present, pin_value = _explicit_pin(carrier)
        if pin_present:
            pinned = pin_value

    return {
        "branch": branch,
        "build_id": build_id,
        "targets": targets,
        "require_proxy": require_proxy,
        "pinned": pinned,
    }


def freeze_accepted_selection(*, branch, targets, build_id, pinned, require_proxy):
    """Validate + copy an accepted selection into canonical shape.

    Every target depot/GID must be a positive uint64 ID. Unknown
    ``build_id`` is refused when the selection is pinned (always,
    even with empty targets) or when it is proxy-required with
    non-empty targets — an actual file job, where an old installed
    build must never be stamped under new targets. A proxy-required
    selection with empty targets (local entitlement-only config, no
    download) and unpinned/non-required selections may carry unknown
    build identity; it then stays ``None`` — no build is invented.

    Raises fixed credential-safe ``ValueError``\\ s; performs no I/O.
    """
    clean_branch = (
        branch.strip()
        if isinstance(branch, str) and branch.strip()
        else "public"
    )
    if not isinstance(targets, Mapping):
        raise ValueError(_INVALID_TARGET)
    clean_targets = {}
    for raw_depot, raw_gid in targets.items():
        depot = positive_uint64_id(raw_depot)
        gid = positive_uint64_id(raw_gid)
        if depot is None or gid is None:
            raise ValueError(_INVALID_TARGET)
        clean_targets[depot] = gid

    clean_build = positive_uint64_id(build_id)
    clean_pinned = bool(pinned)
    clean_require = bool(require_proxy)
    if clean_pinned and clean_build is None:
        raise ValueError(_PINNED_NEEDS_BUILD)
    if clean_require and clean_targets and clean_build is None:
        raise ValueError(_REQUIRED_NEEDS_BUILD)

    return {
        "branch": clean_branch,
        "build_id": clean_build,
        "targets": clean_targets,
        "require_proxy": clean_require,
        "pinned": clean_pinned,
    }


def apply_accepted_selection(job_data, selection):
    """Return a copy of ``job_data`` stamped with the accepted selection.

    ``selection`` must be a dict in canonical snapshot shape (all five
    keys present); anything else raises a fixed credential-safe
    ``ValueError``, as does a non-mapping ``job_data``. The selection
    is re-validated through :func:`freeze_accepted_selection` against
    the EFFECTIVE require flag (job's own flags OR the snapshot flag,
    computed before validation), so a pinned selection (always) or an
    effectively-required selection with non-empty targets and unknown
    build identity is refused here too; a proxy-required empty-target
    entitlement-only selection is not.

    Stamping rules:

    * ``branch`` = accepted branch.
    * ``manifest_overrides`` and ``_live_gids`` = EXACTLY the accepted
      targets (independent copies); ``manifests`` gets the accepted
      map overlaid on its other, unselected existing entries (an old
      GID for a selected depot never survives) — EXCEPT for a required
      or pinned file job whose accepted (branch, build) does not match
      the job's original known identity: then ``manifests`` is EXACTLY
      the accepted targets, because preserving foreign-build GIDs
      would relabel them under the new build (identity laundering).
      Unselected depots then stay visible to callers outside this
      module, which may refuse insufficient targets. Legacy
      unflagged/non-file jobs keep the preserve-overlay behavior.
    * A known ``build_id`` is ALWAYS stamped as ``buildid``,
      independent of pin state. Unknown build stamps nothing (the
      job's existing value, if any, is left untouched — nothing is
      invented).
    * ``_require_proxy``/``require_proxy`` = original OR accepted
      (a required route is never weakened).
    * Pinned: ``pin_build``/``_pin_build`` = True,
      ``pinned_build_id`` = accepted build, and
      ``is_rollback``/``_is_rollback`` = True.
    * Unpinned: ``pin_build``/``_pin_build`` are explicitly False and
      any stale ``pinned_build_id`` is REMOVED, while the job's
      independent rollback markers are preserved untouched (unpinning
      is not un-rolling-back).
    * Ownership record: the FROZEN canonical snapshot (all five keys,
      targets copied, JSON-plain values only — no credentials/keys) is
      stored under the private ``_accepted_selection`` key, and
      ``selected_depots_list`` is ALWAYS reset to exactly the accepted
      target depot IDs. Follow-on reparsing must anchor to this
      record (see :func:`build_selection_snapshot`) instead of
      re-deriving scope from top-level fields a parser can overwrite.

    The input job dict is not mutated; the three target maps in the
    result are fresh dicts. No settings writes.
    """
    if not isinstance(job_data, Mapping) or not isinstance(selection, Mapping):
        raise ValueError(_INVALID_SELECTION)
    if any(key not in selection for key in _SELECTION_KEYS):
        raise ValueError(_INVALID_SELECTION)

    # Effective require is computed BEFORE validation: the job's own
    # required-route flags OR the snapshot flag. Freezing against the
    # snapshot flag alone would let a required job (unknown build,
    # non-empty targets) bypass the known-build guard and then be
    # stamped as required anyway — the never-weaken invariant is
    # owned here, independent of what the UI carried.
    effective_require = (
        bool(job_data.get("_require_proxy"))
        or bool(job_data.get("require_proxy"))
        or bool(selection.get("require_proxy"))
    )
    frozen = freeze_accepted_selection(
        branch=selection.get("branch"),
        targets=selection.get("targets"),
        build_id=selection.get("build_id"),
        pinned=selection.get("pinned"),
        require_proxy=effective_require,
    )
    accepted = frozen["targets"]

    result = dict(job_data)
    result["branch"] = frozen["branch"]
    result["manifest_overrides"] = dict(accepted)
    result["_live_gids"] = dict(accepted)

    # Identity guard for file jobs: preserve unselected existing
    # manifests only when the accepted (branch, known build) matches
    # the job's original known identity. Branch change, known-build
    # change, or an original identity that cannot be proven (missing/
    # unknown branch or build) means the old GIDs are foreign to the
    # accepted build — drop them rather than relabeling them.
    file_job = frozen["pinned"] or (
        frozen["require_proxy"] and bool(accepted)
    )
    job_branch = _carrier_branch(job_data)
    job_build_present, job_build = _explicit_build(job_data)
    identity_match = (
        job_build_present
        and job_build is not None
        and frozen["build_id"] is not None
        and job_branch is not None
        and job_branch == frozen["branch"]
        and job_build == frozen["build_id"]
    )
    if file_job and not identity_match:
        result["manifests"] = dict(accepted)
    else:
        merged = {}
        existing = result.get("manifests")
        if isinstance(existing, Mapping):
            for raw_depot, gid in existing.items():
                depot = positive_uint64_id(raw_depot)
                if depot is not None and depot in accepted:
                    continue  # selected depot: accepted GID replaces old
                merged[raw_depot] = gid
        merged.update(accepted)
        result["manifests"] = merged

    if frozen["build_id"] is not None:
        result["buildid"] = frozen["build_id"]

    result["_require_proxy"] = frozen["require_proxy"]
    result["require_proxy"] = frozen["require_proxy"]

    if frozen["pinned"]:
        result["pin_build"] = True
        result["_pin_build"] = True
        result["pinned_build_id"] = frozen["build_id"]
        result["is_rollback"] = True
        result["_is_rollback"] = True
    else:
        result["pin_build"] = False
        result["_pin_build"] = False
        result.pop("pinned_build_id", None)
        # is_rollback/_is_rollback markers are preserved as-is.

    result["_accepted_selection"] = {
        "branch": frozen["branch"],
        "build_id": frozen["build_id"],
        "targets": dict(frozen["targets"]),
        "require_proxy": frozen["require_proxy"],
        "pinned": frozen["pinned"],
    }
    result["selected_depots_list"] = list(frozen["targets"].keys())

    return result
