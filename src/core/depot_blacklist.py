"""Canonical depot blacklist (pure data, Qt-free).

Moved out of ``ui.assets`` so non-UI layers (``core``, ``utils``,
``managers``) can import it without pulling Qt. ``ui.assets`` re-exports
this list for backwards compatibility.
"""

DEPOT_BLACKLIST = [
    228981,
    228982,
    228983,
    228984,
    228985,
    228986,
    228987,
    228988,
    228989,
    229000,
    229001,
    229002,
    229003,
    229004,
    229005,
    229006,
    229007,
    229010,
    229011,
    229012,
    229020,
    229030,
    229031,
    229032,
    229033,
    228990,
    239142,
    798541,
    798542,
    798543,
    1034630,
]

DEPOT_BLACKLIST_STR = {str(d) for d in DEPOT_BLACKLIST}


def all_shared_redists(shared_redists):
    """Union of known shared redist depots with the blacklist (as strings)."""
    return set(shared_redists) | set(DEPOT_BLACKLIST_STR)
