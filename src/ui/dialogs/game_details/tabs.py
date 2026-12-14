"""Qt-free tab declaration for GameDetailsDialogV2.

One ordered list of page slots; ``details_tabs`` filters the gated slots
by the caller's capability flags. ``build``/``on_select`` are method-name
strings resolved by the dialog (``getattr(self, ...)``), so this module
never imports Qt or builds a page.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class DetailTab:
    key: str
    label: str
    build: str
    on_select: str | None = None


# (key, label, gating details_tabs() kwarg or None, on_select) in page order.
# Workshop is always present (its button may still be hidden); gating only
# decides whether the slot exists at all. on_select runs on first selection to
# kick off that page's load; table pages need only their build.
_SLOTS = (
    ("info", "Info", None, None),
    ("depots", "Depots", "has_depots", None),
    ("builds", "Builds", None, "_ensure_builds_loaded"),
    ("tools", "Tools", None, None),
    ("achievements", "Achievements", "has_cheevos", "_ensure_achievements_loaded"),
    ("workshop", "Workshop", None, "_ensure_workshop_loaded"),
    ("tickets", "Tickets", None, None),
    ("luafix", "LuaFix", "has_luafix", "_ensure_luafix_loaded"),
)


def details_tabs(*, has_depots: bool, has_cheevos: bool, has_luafix: bool) -> tuple[DetailTab, ...]:
    """Return the dialog's tabs in stable page order for the given flags."""
    flags = {"has_depots": has_depots, "has_cheevos": has_cheevos, "has_luafix": has_luafix}
    return tuple(
        DetailTab(key, label, f"_init_{key}_tab", on_select)
        for key, label, gate, on_select in _SLOTS
        if gate is None or flags[gate]
    )


__all__ = ["DetailTab", "details_tabs"]
