"""Qt-free tab declaration for GameDetailsDialogV2.

``details_tabs`` returns the dialog's page slots in stable order, gated by
the caller's capability flags, with ``extra_tabs`` appended.  Each slot's
``build``/``on_select`` are zero-argument callables.  A builder either
returns the widget to place in the page holder or, legacy-style, appends
its page to the dialog's stacked widget and returns ``None``.
"""

from dataclasses import dataclass
from typing import Any, Callable


def _validate_fields(key, label, build, on_select) -> None:
    if not isinstance(key, str):
        raise TypeError("DetailTab key must be a string")
    if not key.strip():
        raise ValueError("DetailTab key must not be blank")
    if not isinstance(label, str):
        raise TypeError("DetailTab label must be a string")
    if not label.strip():
        raise ValueError("DetailTab label must not be blank")
    if not callable(build):
        raise TypeError("DetailTab build must be callable")
    if on_select is not None and not callable(on_select):
        raise TypeError("DetailTab on_select must be callable or None")


@dataclass(frozen=True)
class DetailTab:
    key: str
    label: str
    build: Callable[[], Any]
    on_select: Callable[[], Any] | None = None

    def __post_init__(self) -> None:
        _validate_fields(self.key, self.label, self.build, self.on_select)


# Keys owned by the built-in pages, whether or not a given instance shows
# them: an extra tab may not reuse one (the dialog keys special cases off
# ``workshop``/``luafix``).
_BUILTIN_KEYS = frozenset({
    "info", "depots", "builds", "tools",
    "achievements", "workshop", "tickets", "luafix",
})


def details_tabs(
    dialog,
    *,
    has_depots: bool,
    has_cheevos: bool,
    has_luafix: bool,
    extra_tabs=(),
) -> tuple[DetailTab, ...]:
    """Return the dialog's tabs in stable page order for the given flags.

    Built-in slots hold the dialog's bound methods directly; ``extra_tabs``
    are appended after them in the order given.
    """
    if dialog is None:
        raise TypeError("details_tabs() requires a dialog instance")
    extras = []
    seen = set(_BUILTIN_KEYS)
    for extra in extra_tabs:
        if not isinstance(extra, DetailTab):
            raise TypeError("extra_tabs items must be DetailTab instances")
        if extra.key in seen:
            raise ValueError(f"duplicate DetailTab key: {extra.key!r}")
        seen.add(extra.key)
        extras.append(extra)
    tabs = [DetailTab("info", "Overview", dialog._init_info_tab)]
    if has_depots:
        tabs.append(DetailTab("depots", "Depots", dialog._init_depots_tab))
    tabs.append(DetailTab(
        "builds", "Builds", dialog._init_builds_tab, dialog._ensure_builds_loaded,
    ))
    tabs.append(DetailTab("tools", "Tools", dialog._init_tools_tab))
    if has_cheevos:
        tabs.append(DetailTab(
            "achievements", "Achievements",
            dialog._init_achievements_tab, dialog._ensure_achievements_loaded,
        ))
    tabs.append(DetailTab(
        "workshop", "Workshop", dialog._init_workshop_tab, dialog._ensure_workshop_loaded,
    ))
    tabs.append(DetailTab("tickets", "Tickets", dialog._init_tickets_tab))
    if has_luafix:
        tabs.append(DetailTab(
            "luafix", "LuaFix", dialog._init_luafix_tab, dialog._ensure_luafix_loaded,
        ))
    tabs.extend(extras)
    return tuple(tabs)


__all__ = ["DetailTab", "details_tabs"]
