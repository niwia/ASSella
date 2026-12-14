import logging
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QPushButton,
    QWidget,
)

logger = logging.getLogger(__name__)

TAB_ACCELA = "accela"
TAB_ATOM = "at0m"
TAB_STEAM = "steam"

ALL_TABS = (TAB_ACCELA, TAB_ATOM, TAB_STEAM)


class LibraryTabBar(QWidget):
    """
    Flat Metro-inspired source bar for the Game Library.

    Idle (no search query) it is a single-select tab strip: clicking a
    button switches the normal source and emits ``current_tab_changed``.

    While a search is active it becomes a set of toggle filters: clicking
    a button narrows the search to that source, clicking it again removes
    the filter (all sources), and the choice is reported through
    ``source_filter_changed`` (a tab name, or ``None`` for all sources)
    without disturbing the normal tab the search started from.
    """

    current_tab_changed = pyqtSignal(str)
    source_filter_changed = pyqtSignal(object)

    def __init__(
        self,
        accent_color: str = "#a1c9fd",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.accent_color = accent_color
        self._current_tab = TAB_ACCELA
        self._search_mode = False
        self._source_filter: Optional[str] = None

        self._counts = {
            TAB_ACCELA: 0,
            TAB_ATOM: 0,
            TAB_STEAM: 0,
        }
        self._is_scanning = {
            TAB_STEAM: False,
        }

        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.btn_accela = QPushButton("ASSella")
        self.btn_accela.setCheckable(True)
        self.btn_accela.setFixedHeight(34)
        self.btn_accela.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_accela.setAccessibleName("ASSella games")
        self.btn_accela.setToolTip("ASSella games")
        self.btn_accela.clicked.connect(lambda: self._on_button_clicked(TAB_ACCELA))

        self.btn_atom = QPushButton("AT0-M")
        self.btn_atom.setCheckable(True)
        self.btn_atom.setFixedHeight(34)
        self.btn_atom.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_atom.setAccessibleName("AT0-M games")
        self.btn_atom.setToolTip("AT0-M games")
        self.btn_atom.clicked.connect(lambda: self._on_button_clicked(TAB_ATOM))

        self.btn_steam = QPushButton("Steam (Beta)")
        self.btn_steam.setCheckable(True)
        self.btn_steam.setFixedHeight(34)
        self.btn_steam.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_steam.setAccessibleName("Steam games")
        self.btn_steam.setToolTip("Steam games")
        self.btn_steam.clicked.connect(lambda: self._on_button_clicked(TAB_STEAM))

        self._buttons = {
            TAB_ACCELA: self.btn_accela,
            TAB_ATOM: self.btn_atom,
            TAB_STEAM: self.btn_steam,
        }

        layout.addWidget(self.btn_accela)
        layout.addWidget(self.btn_atom)
        layout.addWidget(self.btn_steam)
        layout.addStretch()

        self._apply_styles()
        self._update_tab_state()

    def add_right_widget(self, widget: QWidget) -> None:
        """Add a widget (such as the Sort button) aligned to the right side of the tab bar."""
        self.layout().addWidget(widget)

    def _on_button_clicked(self, tab: str) -> None:
        if self._search_mode:
            # Toggle narrowing: same source again un-filters to all sources.
            self._source_filter = None if self._source_filter == tab else tab
            self._update_tab_state()
            self.source_filter_changed.emit(self._source_filter)
            return
        self.set_current_tab(tab)

    # -- search-mode filter API ------------------------------------------------

    def is_search_mode(self) -> bool:
        return self._search_mode

    def set_search_mode(self, enabled: bool) -> None:
        """Switch between normal tabs and search source filters (no signals)."""
        self._search_mode = bool(enabled)
        if not self._search_mode:
            self._source_filter = None
        self._update_tab_state()

    def current_source_filter(self) -> Optional[str]:
        """The narrowed search source, or None when searching all sources."""
        return self._source_filter if self._search_mode else None

    def set_source_filter(self, tab: Optional[str]) -> None:
        """Programmatically sync the narrowed source (never emits)."""
        self._source_filter = tab if tab in ALL_TABS else None
        self._update_tab_state()

    # -- styles ------------------------------------------------------------------

    def _apply_styles(self) -> None:
        # Ink/tints follow the library surface (parent dialog background,
        # else the saved background): inactive tabs were white-on-light and
        # the always-black checked ink vanished on dark accents.
        from utils.color_utils import get_best_foreground_color, surface_overlay_rgb

        _bg = str(getattr(self.parentWidget(), "background_color", "") or "")
        if not _bg:
            try:
                from utils.settings import get_settings

                _bg = str(get_settings().value("background_color", "#111318"))
            except Exception as e:
                logger.debug(f"[LibraryTabBar] Could not read background color: {e}")
                _bg = "#111318"
        _ov = surface_overlay_rgb(_bg)
        _ink = get_best_foreground_color(_bg, dark_color="#121214", light_color="#FFFFFF")
        # Pill chips: tinted outline when idle; the active source is a solid
        # ink pill (white on dark themes, dark on light ones) like the
        # redesign's white active chip. Accent only marks keyboard focus.
        style = f"""
            QPushButton {{
                background-color: rgba({_ov}, 0.06);
                color: rgba({_ov}, 0.78);
                border: 1px solid rgba({_ov}, 0.18);
                border-radius: 17px;
                padding: 0px 14px;
                font-family: "Segoe UI", "Noto Sans", sans-serif;
                font-size: 12px;
                font-weight: 600;
                letter-spacing: 0.3px;
            }}
            QPushButton:hover {{
                background-color: rgba({_ov}, 0.12);
                color: {_ink};
            }}
            QPushButton:pressed {{
                background-color: rgba({_ov}, 0.18);
                color: {_ink};
            }}
            QPushButton:focus {{
                border: 2px solid {self.accent_color};
                color: {_ink};
            }}
            QPushButton:checked {{
                background-color: {_ink};
                color: {_bg};
                border: 1px solid {_ink};
                font-weight: 700;
            }}
            QPushButton:checked:hover {{
                background-color: {_ink};
                color: {_bg};
            }}
            QPushButton:disabled {{
                background-color: rgba({_ov}, 0.04);
                color: rgba({_ov}, 0.35);
                border-color: rgba({_ov}, 0.10);
            }}
        """
        for btn in self._buttons.values():
            btn.setStyleSheet(style)

    def current_tab(self) -> str:
        return self._current_tab

    def set_current_tab(self, tab: str) -> None:
        if tab not in self._buttons:
            tab = TAB_ACCELA
        if self._current_tab == tab and self._buttons[tab].isChecked() and not self._search_mode:
            return
        self._current_tab = tab
        self._update_tab_state()
        self.current_tab_changed.emit(self._current_tab)

    def update_counts(
        self,
        accela: Optional[int] = None,
        atom: Optional[int] = None,
        steam: Optional[int] = None,
    ) -> None:
        """Update count labels on the tab buttons."""
        if accela is not None:
            self._counts[TAB_ACCELA] = accela
        if atom is not None:
            self._counts[TAB_ATOM] = atom
        if steam is not None:
            self._counts[TAB_STEAM] = steam

        self._refresh_button_text()

    def set_scanning(self, tab: str, scanning: bool) -> None:
        """Mark a tab as currently scanning in background."""
        self._is_scanning[tab] = scanning
        self._refresh_button_text()

    def _refresh_button_text(self) -> None:
        c_accela = self._counts[TAB_ACCELA]
        c_atom = self._counts[TAB_ATOM]
        c_steam = self._counts[TAB_STEAM]

        self.btn_accela.setText(f"ASSella {c_accela}" if c_accela > 0 else "ASSella")
        self.btn_atom.setText(f"AT0-M {c_atom}" if c_atom > 0 else "AT0-M")
        if self._is_scanning.get(TAB_STEAM):
            self.btn_steam.setText("Steam (Beta) \u2026")
        elif c_steam > 0:
            self.btn_steam.setText(f"Steam (Beta) {c_steam}")
        else:
            self.btn_steam.setText("Steam (Beta)")

    def _update_tab_state(self) -> None:
        for tab_key, btn in self._buttons.items():
            if self._search_mode:
                checked = tab_key == self._source_filter
            else:
                checked = tab_key == self._current_tab
            btn.blockSignals(True)
            btn.setChecked(checked)
            btn.blockSignals(False)
