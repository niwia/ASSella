"""Ordered shell page registry (Qt-free).

Maps each stable lowercase page id to its tab label, dispatch handler and
tooltip. Handlers receive the main window and resolve its navigation
methods at call time, so late-bound/stubbed window methods are honoured.
"""

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ShellPage:
    label: str
    handler: Callable[[Any], None]
    tooltip: str = ""


def _show_home(window: Any) -> None:
    window.show_home()


def _open_health(window: Any) -> None:
    fn = getattr(window, "open_health", None)
    if callable(fn):
        fn()
    else:
        window.open_settings(initial_tab="Health")


def _open_game_library(window: Any) -> None:
    window.open_game_library()


def _open_settings(window: Any) -> None:
    window.open_settings()


def _toggle_downloads_surface(window: Any) -> None:
    window.toggle_downloads_surface()


SHELL_PAGES = {
    "home": ShellPage("Home", _show_home),
    "health": ShellPage("Health", _open_health, "Show health"),
    "library": ShellPage("Library", _open_game_library),
    "settings": ShellPage("Settings", _open_settings),
    "downloads": ShellPage("Downloads", _toggle_downloads_surface, "Show downloads"),
}
