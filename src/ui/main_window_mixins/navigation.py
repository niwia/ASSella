import logging
from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication

from ui.shell_pages import SHELL_PAGES

logger = logging.getLogger(__name__)


class MainWindowNavigationMixin:
    """Mixin handling inline shell navigation (Home/Settings/Health/Library/Downloads)."""

    def _ensure_downloads_escape_shortcut(self):
        shortcut = getattr(self, "_downloads_escape_shortcut", None)
        if shortcut is None:
            shortcut = QShortcut(QKeySequence("Escape"), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.setEnabled(False)
            shortcut.activated.connect(self._handle_shell_escape)
            self._downloads_escape_shortcut = shortcut
        return shortcut

    def _handle_shell_escape(self) -> None:
        """Escape: Downloads goes back to the previous page, else Home."""
        if getattr(self, "_downloads_open", False):
            self.close_downloads_surface()
        elif self._shell_current_page() not in ("home", "downloads"):
            self.show_home()

    def _update_shell_escape_shortcut(self) -> None:
        if getattr(self, "_shell_page", "home") == "home" and not getattr(
            self, "_downloads_open", False
        ):
            shortcut = getattr(self, "_downloads_escape_shortcut", None)
            if shortcut is not None:
                shortcut.setEnabled(False)
            return
        self._ensure_downloads_escape_shortcut().setEnabled(True)

    # -- Inline shell pages (Home / Settings / Library / Downloads) ---------

    def _shell_current_page(self) -> str:
        page = getattr(self, "_shell_page", "home") or "home"
        return page if page in SHELL_PAGES else "home"

    def _insert_shell_page_widget(self, widget) -> None:
        """Insert an embedded page inline, before the home main container."""
        if widget is None or getattr(self, "layout", None) is None:
            return
        if self.layout.indexOf(widget) >= 0:
            return
        main_container = getattr(self, "main_container", None)
        index = self.layout.indexOf(main_container) if main_container is not None else -1
        if index >= 0:
            self.layout.insertWidget(index, widget, 1)
        else:
            self.layout.addWidget(widget, 1)

    def _pause_embedded_settings(self, *, refresh: bool = True) -> None:
        """Save/stop the embedded Settings page and hide it (widget retained)."""
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is None:
            return
        try:
            dialog._pause_for_embedded_hide()
        except Exception:
            logger.warning("[Shell] Saving embedded Settings failed", exc_info=True)
        try:
            dialog.hide()
        except RuntimeError:
            logger.debug("[Shell] Embedded Settings already deleted on hide")
        if refresh and not getattr(self, "_shell_shutting_down", False):
            for name in ("_check_network_connections_async", "refresh_hubcap_stats"):
                fn = getattr(self, name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        logger.warning(f"[Shell] Post-Settings refresh {name} failed", exc_info=True)

    def _pause_embedded_library(self) -> None:
        """Stop the embedded Library page's workers and hide it (retained)."""
        dialog = getattr(self, "_library_dialog", None)
        if dialog is None:
            return
        try:
            dialog._pause_for_embedded_hide()
        except Exception:
            logger.warning("[Shell] Pausing embedded Library failed", exc_info=True)
        try:
            dialog.hide()
        except RuntimeError:
            logger.debug("[Shell] Embedded Library already deleted on hide")

    def _resume_embedded_settings(self) -> None:
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None:
            try:
                dialog._resume_embedded()
            except Exception:
                logger.warning("[Shell] Resuming embedded Settings failed", exc_info=True)

    def _resume_embedded_library(self) -> None:
        dialog = getattr(self, "_library_dialog", None)
        if dialog is not None:
            try:
                dialog._resume_embedded()
            except Exception:
                logger.warning("[Shell] Resuming embedded Library failed", exc_info=True)

    def _hide_downloads_for_navigation(self) -> None:
        """Hide the Downloads surface without restoring any previous page."""
        if not getattr(self, "_downloads_open", False):
            return
        self._downloads_open = False
        shortcut = getattr(self, "_downloads_escape_shortcut", None)
        if shortcut is not None:
            shortcut.setEnabled(False)
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            surface.hide()
        self._downloads_saved_visibility = None
        self._update_downloads_button_text()

    def _finish_shell_navigation(self, page: str) -> None:
        """Publish the new page to chrome/Escape handling after a switch."""
        self._shell_page = page
        self._sync_shell_chrome()
        # "+ Add game" is a Home headline action only (its row already
        # hides with the Home sections; this keeps the button itself
        # out of non-Home focus/tab order too).
        add_game = getattr(self, "add_game_button", None)
        if add_game is not None:
            add_game.setVisible(str(page).strip().lower() == "home")
        self._update_shell_escape_shortcut()

    def open_downloads_surface(self):
        """Show the Downloads surface, hiding (not destroying) main content."""
        if getattr(self, "_shell_shutting_down", False):
            return getattr(self, "downloads_surface", None)
        if getattr(self, "_downloads_open", False):
            return getattr(self, "downloads_surface", None)
        previous_page = self._shell_current_page()
        if previous_page in ("settings", "health"):
            self._pause_embedded_settings()
        elif previous_page == "library":
            self._pause_embedded_library()
        surface = self._ensure_downloads_surface()
        main_container = getattr(self, "main_container", None)
        bottom_widget = getattr(self, "bottom_widget", None)
        saved = []
        for widget in (main_container, bottom_widget):
            if widget is not None:
                # isHidden() is the widget's own flag (unlike isVisible(),
                # which ancestors also affect), so each section comes back
                # exactly as it was before the surface opened.
                saved.append((widget, not widget.isHidden()))
                widget.hide()
        self._downloads_saved_visibility = saved
        surface.show()
        self._downloads_open = True
        # Reopen on the current state, never a stale snapshot.
        last_state = getattr(self, "_downloads_last_state", None)
        if last_state is not None:
            surface.render(last_state, stealth=self._downloads_job_is_proxied())
        name, subtitle, detail, appid = getattr(
            self, "_downloads_active_info", ("", "", "", None)
        )
        if name:
            surface.set_active(name, subtitle, detail, appid=appid)
        surface.set_queue(list(getattr(self, "_downloads_queue_rows", []) or []))
        shortcut = self._ensure_downloads_escape_shortcut()
        shortcut.setEnabled(True)
        tab = getattr(self, "shell_downloads_button", None)
        if tab is not None:
            tab.setToolTip("Back to main view (Esc)")
        self._update_downloads_button_text()
        surface.setFocus()
        self._shell_previous_page = previous_page
        self._shell_page = "downloads"
        self._sync_shell_chrome()
        self._update_shell_escape_shortcut()
        return surface

    def close_downloads_surface(self) -> None:
        """Back from Downloads: restore the page it was opened from."""
        if not getattr(self, "_downloads_open", False):
            return
        previous = getattr(self, "_shell_previous_page", "home")
        target = "home"
        if previous in ("settings", "health") and getattr(self, "_settings_dialog", None) is not None:
            target = previous
        elif previous == "library" and getattr(self, "_library_dialog", None) is not None:
            target = "library"
        self._close_downloads_surface_to(target)

    def _close_downloads_surface_to(self, target: str) -> None:
        """Hide Downloads and land on ``target`` (home sections restored as saved)."""
        if not getattr(self, "_downloads_open", False):
            return
        self._downloads_open = False
        shortcut = getattr(self, "_downloads_escape_shortcut", None)
        if shortcut is not None:
            shortcut.setEnabled(False)
        surface = getattr(self, "downloads_surface", None)
        if surface is not None:
            surface.hide()
        for widget, was_visible in (
            getattr(self, "_downloads_saved_visibility", None) or []
        ):
            widget.setVisible(was_visible)
        self._downloads_saved_visibility = None
        self._update_downloads_button_text()
        self._shell_previous_page = "downloads"
        if target == "health" and getattr(self, "_settings_dialog", None) is not None:
            self._resume_embedded_settings()
            self._settings_dialog.show_health_page()
            self._settings_dialog.show()
            self._shell_page = "health"
        elif target == "settings" and getattr(self, "_settings_dialog", None) is not None:
            self._resume_embedded_settings()
            self._settings_dialog.show()
            self._shell_page = "settings"
        elif target == "library" and getattr(self, "_library_dialog", None) is not None:
            self._resume_embedded_library()
            self._library_dialog.show()
            self._shell_page = "library"
        else:
            self._shell_page = "home"
            for widget in (
                getattr(self, "main_container", None),
                getattr(self, "bottom_widget", None),
            ):
                if widget is not None:
                    widget.setVisible(True)
            self._focus_downloads_entry()
        self._sync_shell_chrome()
        self._update_shell_escape_shortcut()

    def _focus_downloads_entry(self) -> None:
        """Return focus to the visible Downloads entry (bar if shown, else tab)."""
        bar = getattr(self, "downloads_bar", None)
        if bar is not None and bar.isVisible():
            bar.setFocus()
            return
        tab = getattr(self, "shell_downloads_button", None)
        if tab is not None and tab.isVisible():
            tab.setFocus()

    def toggle_downloads_surface(self, _checked: bool = False) -> None:
        if getattr(self, "_downloads_open", False):
            self.close_downloads_surface()
        else:
            self.open_downloads_surface()

    def show_home(self) -> None:
        """Navigate back to the Home page (saving/pausing the current page)."""
        if getattr(self, "_shell_shutting_down", False):
            return
        if getattr(self, "_shell_transitioning", False):
            return
        current = self._shell_current_page()
        was_downloads = getattr(self, "_downloads_open", False)
        self._shell_transitioning = True
        try:
            if was_downloads:
                self._hide_downloads_for_navigation()
            elif current in ("settings", "health"):
                self._pause_embedded_settings()
            elif current == "library":
                self._pause_embedded_library()
            for dialog in (
                getattr(self, "_settings_dialog", None),
                getattr(self, "_library_dialog", None),
            ):
                if dialog is not None:
                    try:
                        dialog.hide()
                    except RuntimeError:
                        logger.debug("[Shell] Embedded page already deleted on hide")
            for widget in (
                getattr(self, "main_container", None),
                getattr(self, "bottom_widget", None),
            ):
                if widget is not None:
                    widget.setVisible(True)
            self._shell_previous_page = current
        finally:
            self._shell_transitioning = False
        self._finish_shell_navigation("home")
        if was_downloads:
            self._focus_downloads_entry()

    def _open_embedded_settings_page(
        self, page: str, initial_tab: Optional[str] = None
    ):
        """Shared Settings/Health entry: one lazy dialog, two shell pages.

        Settings and Health are the same embedded dialog (Health hides
        the sidebar); ``page`` selects which top-level page lands.  Modal
        callers keep the standalone exec + post-close hooks, a repeated
        call re-selects on the live dialog, an internal Settings<->Health
        switch skips pause/resume, and any other entry lazily creates or
        resumes the dialog without touching the previous-page/focus
        semantics of the original pair.
        """
        if getattr(self, "_shell_shutting_down", False):
            return getattr(self, "_settings_dialog", None)
        from ui.dialogs.settings import SettingsDialog
        from utils.font_safety import wait_for_probe

        wait_for_probe()  # normally long finished; see utils/font_safety.py
        is_health = page == "health"
        modal_tab = "Health" if is_health else initial_tab
        # Modal callers (Game Details LuaTools/info, DownloadBackend) run
        # code synchronously on return (auth/plugin rechecks), so an inline
        # page behind their modal would be blocked and return stale state.
        # Those keep the old standalone exec + post-close hooks; only a
        # non-main-window active modal takes this branch.
        active_modal = QApplication.activeModalWidget()
        if active_modal is not None and active_modal is not self:
            dialog = SettingsDialog(self, initial_tab=modal_tab)
            dialog.exec()
            self._check_network_connections_async()
            self.refresh_hubcap_stats()
            return dialog
        current = self._shell_current_page()
        dialog = getattr(self, "_settings_dialog", None)
        if dialog is not None and current == page:
            if is_health:
                dialog.show_health_page()
            else:
                dialog.select_tab(initial_tab)
            dialog.show()
            self._sync_shell_chrome()
            self._update_shell_escape_shortcut()
            dialog.setFocus()
            return dialog
        if dialog is not None and current in ("settings", "health"):
            # Same live dialog, internal switch: no pause/save or worker
            # restart — just swap the shown page; the dialog remembers
            # the Settings page being left when heading to Health.
            self._shell_transitioning = True
            try:
                if is_health:
                    dialog.show_health_page()
                else:
                    dialog.show_settings_page(initial_tab)
                dialog.show()
                self._shell_previous_page = current
            finally:
                self._shell_transitioning = False
            self._finish_shell_navigation(page)
            dialog.setFocus()
            return dialog
        self._shell_transitioning = True
        try:
            if current == "library":
                self._pause_embedded_library()
            elif current == "downloads":
                self._hide_downloads_for_navigation()
            if dialog is None:
                dialog = SettingsDialog(
                    self, initial_tab=modal_tab, embedded=True
                )
                self._settings_dialog = dialog
                self._insert_shell_page_widget(dialog)
            else:
                self._resume_embedded_settings()
                self._insert_shell_page_widget(dialog)
                if not is_health:
                    dialog.show_settings_page(initial_tab)
            if is_health:
                dialog.show_health_page()
            for widget in (
                getattr(self, "main_container", None),
                getattr(self, "bottom_widget", None),
            ):
                if widget is not None:
                    widget.hide()
            dialog.show()
            self._shell_previous_page = current
        finally:
            self._shell_transitioning = False
        self._finish_shell_navigation(page)
        dialog.setFocus()
        return dialog

    def open_settings(self, initial_tab: Optional[str] = None):
        """Navigate inline to the (lazily built, reused) Settings page."""
        if getattr(self, "_shell_shutting_down", False):
            return getattr(self, "_settings_dialog", None)
        # Health is its own top-level shell page (same embedded dialog,
        # sidebar hidden) — deep links to it land there, never in Settings.
        if initial_tab is not None and str(initial_tab).strip().lower() == "health":
            return self.open_health()
        return self._open_embedded_settings_page("settings", initial_tab)

    def open_health(self):
        """Navigate inline to Health: the embedded Settings dialog's Health
        page shown full-width with its sidebar hidden (no second dialog,
        no duplicate Health workers — the page is built once, lazily)."""
        return self._open_embedded_settings_page("health")

    def open_game_library(self, show_details_for_appid: Optional[str] = None):
        """Navigate inline to the (lazily built, reused) Game Library page."""
        if getattr(self, "_shell_shutting_down", False):
            return getattr(self, "_library_dialog", None)
        from ui.dialogs.gamelibrary import GameLibraryDialog

        current = self._shell_current_page()
        dialog = getattr(self, "_library_dialog", None)
        if dialog is not None and current == "library":
            dialog.show()
            self._sync_shell_chrome()
            self._update_shell_escape_shortcut()
            if show_details_for_appid:
                dialog._show_details_for_appid(str(show_details_for_appid))
            return dialog
        pending_appid = None
        self._shell_transitioning = True
        try:
            if current in ("settings", "health"):
                self._pause_embedded_settings()
            elif current == "downloads":
                self._hide_downloads_for_navigation()
            if dialog is None:
                # The constructor schedules the deep-linked details dialog.
                dialog = GameLibraryDialog(
                    self,
                    show_details_for_appid=show_details_for_appid,
                    embedded=True,
                )
                self._library_dialog = dialog
                self._insert_shell_page_widget(dialog)
            else:
                # Fresh opening (Home/Settings/Downloads header): default
                # to ASSella. Downloads Back resumes without this reset.
                dialog._reset_to_default_tab()
                self._resume_embedded_library()
                self._insert_shell_page_widget(dialog)
                pending_appid = show_details_for_appid
            for widget in (
                getattr(self, "main_container", None),
                getattr(self, "bottom_widget", None),
            ):
                if widget is not None:
                    widget.hide()
            dialog.show()
            self._shell_previous_page = current
        finally:
            self._shell_transitioning = False
        self._finish_shell_navigation("library")
        dialog.setFocus()
        if pending_appid:
            dialog._show_details_for_appid(str(pending_appid))
        return dialog
