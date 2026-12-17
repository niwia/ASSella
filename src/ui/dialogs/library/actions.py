import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, QMetaObject, Q_ARG, pyqtSlot, QPropertyAnimation, QEasingCurve
from PyQt6.QtWidgets import QWidget
from PyQt6.QtGui import QAction, QIcon
from utils.depot_selection_store import (
    clear_depot_selection,
    load_depot_selection,
    save_depot_selection,
)
from utils.paths import Paths
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QGraphicsOpacityEffect,
    QMenu,
    QListWidgetItem,
)
from ui.dialogs.themed_message_box import ThemedMessageBox
from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
from utils.main_thread import post_to_main_thread
from utils.task_runner import TaskRunner

from ui.dialogs.library.widgets import GameItemWidget, game_is_steam_row

try:
    from core import morrenus_api
except ImportError:
    morrenus_api = None

from utils.helpers import get_base_path

logger = logging.getLogger(__name__)


def _is_verify_request(game_data: dict) -> bool:
    """One predicate for every verify-named branch in this module."""
    return bool(game_data.get("_is_verify") or game_data.get("_operation") == "verify")


def _library_depot_operation(game_data, *, is_verify: bool = False):
    """Contextual depot-selection operation for a Library job (label only).

    Priority: verify, then a pinned/rollback (historical) build, then an
    available update, then an already-installed game, else a new install.
    """
    from ui.dialogs.depot_selection.operations import DepotOperation

    gd = game_data if isinstance(game_data, dict) else {}
    if is_verify or _is_verify_request(gd):
        return DepotOperation.VERIFY
    if (
        gd.get("_is_rollback")
        or gd.get("is_rollback")
        or gd.get("_pin_build")
        or gd.get("pin_build")
        or gd.get("_recommended_build_id")
    ):
        return DepotOperation.INSTALL_SELECTED_BUILD
    if gd.get("update_status") == "update_available":
        return DepotOperation.INSTALL_UPDATE
    nested = gd.get("game_data") if isinstance(gd.get("game_data"), dict) else {}
    installed = any(
        src.get(key)
        for src in (gd, nested)
        for key in ("install_path", "library_path", "installed_depots", "_lock_storage")
    )
    return DepotOperation.APPLY_CHANGES if installed else DepotOperation.INSTALL_GAME


def _job_manifest_targets(parsed_data, game_data):
    """Thin shared snapshot producer for DepotSelectionDialog carriers.

    One owner (``utils.download_selection.build_selection_snapshot``):
    game_data low, parsed_data high; per-depot merge manifests <
    _live_gids < manifest_overrides; branch/build from the same job
    source; require ORs. Depot rows may carry only keys/display
    (SmartUpdate) — GIDs come from the top-level carrier maps. No URL
    is ever carried. A malformed carrier target degrades to an
    empty-target snapshot (branch/require/build preserved) so the
    required accept refuses actionably instead of crashing this slot.
    """
    from utils.download_selection import build_selection_snapshot, positive_uint64_id

    try:
        return build_selection_snapshot(game_data, parsed_data)
    except ValueError:
        parsed = parsed_data if isinstance(parsed_data, dict) else {}
        game = game_data if isinstance(game_data, dict) else {}
        return {
            "branch": str(parsed.get("branch") or game.get("branch") or "public"),
            "build_id": positive_uint64_id(
                parsed.get("pinned_build_id")
                if (parsed.get("_pin_build") or parsed.get("pin_build"))
                else parsed.get("buildid") or game.get("buildid")
            ),
            "targets": {},
            "require_proxy": bool(
                parsed.get("_require_proxy") or parsed.get("require_proxy")
                or game.get("_require_proxy") or game.get("require_proxy")
            ),
            "pinned": bool(parsed.get("_pin_build") or parsed.get("pin_build")),
        }


def _resolve_verify_install_dir(parent: Any, app_id: str, game_data: Optional[dict]) -> Optional[str]:
    """Return the existing on-disk game install directory for Verify, or None.

    Unlike ``resolve_locked_target`` (which normalizes to a Steam library root),
    this confirms the game folder itself exists on disk and belongs to *app_id*,
    so Verify cannot run against a deleted install, a library root, another
    game's folder, or the global ``depots/{appid}.depot`` cache.
    """
    gd = game_data if isinstance(game_data, dict) else {}
    try:
        from utils.game_modes import resolve_installed_game_location
    except Exception as e:
        logger.debug(f"[Library] Verify install-dir resolver unavailable for {app_id}: {e}")
        return None

    candidates = []
    inst = gd.get("install_path")
    if inst:
        candidates.append(str(inst))
    try:
        gm = getattr(parent, "game_manager", None)
        get_game = getattr(gm, "get_game", None) if gm is not None else None
        if callable(get_game):
            igame = get_game(str(app_id))
            if isinstance(igame, dict):
                gm_inst = igame.get("install_path")
                if gm_inst and str(gm_inst) not in candidates:
                    candidates.append(str(gm_inst))
    except Exception as e:
        logger.debug(f"[Library] Verify install dir game_manager lookup failed for {app_id}: {e}")

    for candidate in candidates:
        try:
            resolved = resolve_installed_game_location(
                app_id, {**gd, "install_path": candidate}
            )
            res_path = resolved.get("install_path") if isinstance(resolved, dict) else None
            if res_path and os.path.isdir(str(res_path)):
                return str(res_path)
        except Exception as e:
            logger.debug(
                f"[Library] Verify install dir validation failed for {app_id} "
                f"at {candidate}: {e}"
            )

    if not candidates:
        try:
            resolved = resolve_installed_game_location(app_id, gd)
            res_path = resolved.get("install_path") if isinstance(resolved, dict) else None
            if res_path and os.path.isdir(str(res_path)):
                return str(res_path)
        except Exception as e:
            logger.debug(f"[Library] Verify install dir discovery failed for {app_id}: {e}")

    return None


class DepotSelection(NamedTuple):
    """Outcome of resolving which depots a game should download.

    Returned by :meth:`LibraryActionsMixin._resolve_depot_selection`, which is
    shared by every path that turns a parsed zip into a depot list (batch queue
    and single install/verify) so those paths cannot drift apart again.

    selected_depots:
        Depots already resolved without asking the user, or None if the caller
        still has to obtain a choice from the depot selection dialog.
    cached_selected:
        Depots from a previous selection for this app, or from the installed
        ACF. This is preselection state handed to the dialog, so it must be
        returned separately from ``selected_depots``.
    should_prompt:
        Whether the caller should run its "pick depots" block at all. False
        means the smart-selection cache already answered the question.
    auto_skip:
        A single available depot with auto-skip enabled resolves to that depot
        without showing the dialog.
    """

    selected_depots: Optional[List[str]]
    cached_selected: Optional[List[str]]
    should_prompt: bool
    auto_skip: bool


# Beat interval for the verify host heartbeat: re-touches the dialog's
# loading button so its 60s safety timer does not reset the spinner
# while a long audit/resolution step is still running.
HEARTBEAT_INTERVAL_S = 15.0


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _verify_progress_percent(event: dict) -> int:
    """0..99 percent for a verify_progress event (100 waits for the result)."""
    bytes_total = _as_int(event.get("bytes_total"))
    if bytes_total > 0:
        raw = _as_int(event.get("bytes_checked")) * 100 // bytes_total
    else:
        files_total = _as_int(event.get("files_total"))
        raw = _as_int(event.get("files_checked")) * 100 // files_total if files_total else 0
    return max(0, min(99, raw))


def _fmt_gib(n: int) -> str:
    return f"{n / (1024 ** 3):.2f} GiB"


def _fmt_speed(bytes_per_sec: Optional[float]) -> str:
    if not bytes_per_sec or bytes_per_sec <= 0:
        return ""
    mib = bytes_per_sec / (1024 ** 2)
    if mib >= 1:
        return f"{mib:.0f} MiB/s"
    return f"{bytes_per_sec / 1024:.0f} KiB/s"


def _fmt_eta(seconds: Optional[float]) -> str:
    if seconds is None or seconds != seconds or seconds < 0:  # also NaN
        return ""
    minutes, secs = divmod(int(seconds), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"ETA {hours}h {minutes:02d}m"
    return f"ETA {minutes}m {secs:02d}s"


def _format_verify_progress(
    event: dict, speed_bps: Optional[float] = None
) -> Tuple[int, str]:
    """(percent capped at 99, compact label) for one verify_progress event.

    Pure and Qt-free so the dialog update stays trivial and testable.
    """
    percent = _verify_progress_percent(event)
    files_checked = _as_int(event.get("files_checked"))
    files_total = _as_int(event.get("files_total"))
    bytes_checked = _as_int(event.get("bytes_checked"))
    bytes_total = _as_int(event.get("bytes_total"))
    line1 = f"Verifying files… {percent}% · {files_checked:,} / {files_total:,} files"
    details = [f"{_fmt_gib(bytes_checked)} / {_fmt_gib(bytes_total)}"]
    speed = _fmt_speed(speed_bps)
    if speed:
        details.append(speed)
        if bytes_total > bytes_checked:
            eta = _fmt_eta((bytes_total - bytes_checked) / speed_bps)
            if eta:
                details.append(eta)
    missing = _as_int(event.get("missing"))
    corrupt = _as_int(event.get("corrupt"))
    if missing:
        details.append(f"{missing:,} missing")
    if corrupt:
        details.append(f"{corrupt:,} corrupt")
    return percent, line1 + "\n" + " · ".join(details)


class _LibraryVerifyHost:
    """Qt adapter for :class:`core.verify_flow.VerifySession`.

    The session owns the Verify continuation; this host only renders its
    prompts and performs the terminal action (submit, full fetch, cancel).
    Keeping the Qt boundary here means the state machine stays testable and
    the Library mixin no longer knows which prompt follows which outcome.
    """

    def __init__(self, library, app_id: str, branch: str, name: str, dialog) -> None:
        self._library = library
        self._app_id = str(app_id)
        self._branch = branch
        self._name = name
        self._dialog = dialog
        self._session = None
        # Live audit progress (lazy ThemedProgressDialog + speed deltas).
        self._progress_dialog = None
        self._progress_last = None
        self._progress_done = False

    def attach_session(self, session) -> None:
        """Bind the live session and register this host for shutdown cancel."""
        self._session = session
        reg = getattr(self._library, "_verify_hosts", None)
        if reg is None:
            reg = set()
            self._library._verify_hosts = reg
        reg.add(self)

    def _unregister(self) -> None:
        reg = getattr(self._library, "_verify_hosts", None)
        if reg is not None:
            reg.discard(self)
        self._session = None
        post_to_main_thread(self._close_progress)

    def request_cancel(self) -> None:
        """Cancel the attached session (audit event aborts the worker promptly)."""
        post_to_main_thread(self._close_progress)
        if self._session is not None:
            try:
                self._session.cancel()
            except Exception as e:
                logger.debug(f"[VerifyFlow] Session cancel failed: {e}")

    def heartbeat(self) -> None:
        btn = getattr(self._dialog, "validate_btn", None)
        if btn is not None:
            try:
                btn.set_loading(True)
            except Exception as e:
                logger.debug(f"[VerifyFlow] Verify heartbeat failed: {e}")

    # ── live audit progress ──────────────────────────────────────────────

    def begin_progress(self) -> None:
        """Main thread: arm progress rendering for a new audit run."""
        self._progress_done = False
        self._progress_last = None

    def on_progress(self, event: dict) -> None:
        """Worker-thread audit progress callback; marshals to the GUI thread."""
        try:
            post_to_main_thread(self._update_progress, dict(event or {}))
        except Exception as e:
            logger.debug(f"[VerifyFlow] Verify progress marshal failed: {e}")

    def _progress_speed(self, event: dict) -> Optional[float]:
        """Read speed in bytes/s from event deltas (average as fallback)."""
        prev = self._progress_last
        self._progress_last = dict(event)
        hashed = float(_as_int(event.get("hashed_bytes")))
        elapsed = _as_int(event.get("elapsed_ms")) / 1000.0
        if prev:
            delta_bytes = hashed - float(_as_int(prev.get("hashed_bytes")))
            delta_s = elapsed - _as_int(prev.get("elapsed_ms")) / 1000.0
            if delta_bytes > 0 and delta_s > 0:
                return delta_bytes / delta_s
        if hashed > 0 and elapsed > 0:
            return hashed / elapsed
        return None

    def _update_progress(self, event: dict) -> None:
        """Main-thread dialog update; never raises into the Qt event loop."""
        try:
            from PyQt6 import sip

            if self._progress_done:
                return
            if sip.isdeleted(self._library):
                self._close_progress()
                return
            speed = self._progress_speed(event)
            percent, label = _format_verify_progress(event, speed)
            dlg = self._progress_dialog
            if dlg is None:
                dlg = ThemedProgressDialog(
                    "Verifying files…", "Cancel", 0, 100, self._library
                )
                dlg.canceled.connect(self.request_cancel)
                self._progress_dialog = dlg
                dlg.show()
            if sip.isdeleted(dlg):
                self._progress_dialog = None
                return
            dlg.setLabelText(label)
            dlg.setValue(percent)
        except Exception as e:
            logger.debug(f"[VerifyFlow] Verify progress update failed: {e}")

    def _close_progress(self) -> None:
        """Main thread: finish and forget the progress dialog (idempotent)."""
        self._progress_done = True
        self._progress_last = None
        dlg = self._progress_dialog
        self._progress_dialog = None
        if dlg is None:
            return
        try:
            from PyQt6 import sip

            if not sip.isdeleted(dlg):
                dlg.finish()
        except Exception as e:
            logger.debug(f"[VerifyFlow] Verify progress dialog close failed: {e}")

    def ask(self, prompt):
        return ThemedMessageBox.choices(
            self._library,
            prompt.title,
            prompt.message,
            list(prompt.choices),
            default=prompt.default,
            severity=prompt.severity,
        )

    def ask_findings(self, prompt):
        from ui.dialogs.library.verify_findings_dialog import VerifyFindingsDialog

        dlg = VerifyFindingsDialog(
            self._library, prompt.title, prompt.message, prompt.items
        )
        dlg.exec()
        return dlg.result

    def submit_local(self, local_zip: str, game_data: dict) -> None:
        self._unregister()
        if hasattr(self._library, "_active_fetches"):
            self._library._active_fetches.discard(self._app_id)
        self._library._submit_job(local_zip, game_data, self._dialog)

    def download_full(self, game_data: dict) -> None:
        self._unregister()
        self._library._handle_download_manifest(
            self._app_id, self._name, game_data, self._dialog, branch=self._branch
        )

    def cancel(self) -> None:
        self._unregister()
        self._library._cancel_verify_fetch(self._app_id, self._dialog)

    def warn(self, title: str, message: str) -> None:
        ThemedMessageBox.warning(self._library, title, message)

    def run_async(self, work, done) -> None:
        """Run the session's network step and marshal its result back to Qt."""
        library = self._library

        def _worker():
            stop_evt = threading.Event()

            def _heartbeat_loop():
                while not stop_evt.wait(HEARTBEAT_INTERVAL_S):
                    try:
                        QMetaObject.invokeMethod(
                            library,
                            "_run_on_main_thread",
                            Qt.ConnectionType.QueuedConnection,
                            Q_ARG(object, lambda: self.heartbeat()),
                        )
                    except Exception as hb_err:
                        # Heartbeat failure never cancels the session; it
                        # only stops further beats for this step.
                        logger.debug(f"[VerifyFlow] Verify heartbeat marshal failed: {hb_err}")
                        return

            hb_thread = threading.Thread(
                target=_heartbeat_loop, name="verify-host-heartbeat", daemon=True
            )
            hb_thread.start()
            try:
                try:
                    result = work()
                except Exception as e:
                    logger.error(f"[VerifyFlow] Async step failed: {e}", exc_info=True)
                    from core.verify_flow import ERROR, VerifyOutcome
                    result = VerifyOutcome(ERROR, error=str(e))
                try:
                    def _deliver():
                        # Close the live-progress card before the continuation
                        # (findings dialog / submit flow) can open over it.
                        self._close_progress()
                        done(result)

                    QMetaObject.invokeMethod(
                        library,
                        "_run_on_main_thread",
                        Qt.ConnectionType.QueuedConnection,
                        Q_ARG(object, _deliver),
                    )
                except Exception as e:
                    logger.error(f"[VerifyFlow] Failed to marshal verify result: {e}")
                    try:
                        self.cancel()
                    except Exception as cancel_err:
                        logger.debug(f"[VerifyFlow] Could not cancel after marshal failure: {cancel_err}")
            finally:
                stop_evt.set()

        library.executor.submit(_worker)


class _OwnerCloseWatcher(QObject):
    """Set ``closed_attr`` on the owner when it receives a close event.

    ``sip.isdeleted`` alone is timing-dependent (deferred deletion may not
    have run when a worker completes), so completions check this explicit
    flag as well and drop late UI for closed owners.
    """

    def __init__(self, owner, closed_attr, cancel_attr=None):
        super().__init__(owner)
        self._watched_owner = owner
        self._closed_attr = closed_attr
        self._cancel_attr = cancel_attr

    def eventFilter(self, watched, event):
        if watched is self._watched_owner and event.type() == QEvent.Type.Close:
            try:
                setattr(self._watched_owner, self._closed_attr, True)
            except Exception as e:
                logger.debug(f"[Library] Could not flag owner closed: {e}")
            # Stop between items after close; the item in flight finishes.
            if self._cancel_attr:
                cancel = getattr(self._watched_owner, self._cancel_attr, None)
                if cancel is not None:
                    cancel.set()
        return False


def _run_batch_uninstall(selected_games, uninstall_game, cancelled, progress_cb=None):
    """Uninstall games sequentially. Runs on a worker thread.

    ``uninstall_game`` is ``GameManager.uninstall_game`` with the batch
    call's exact options (compatdata/saves/SLS entries preserved). That
    method is already invoked off the GUI thread by the single-game path
    (``_uninstall_game_async``): it works through files, subprocesses and
    thread-local ``QSettings`` and emits ``library_updated`` from
    ``remove_game`` rather than touching widgets, so it is worker-safe;
    its Stealth-proxy DLC cleanup keeps its own gates and stop-in-finally.
    Cancellation is checked between games only — the game in flight always
    finishes and nothing is force-terminated. Per-game failures (returned
    or raised) are collected in the old summary format and never stop the
    remaining games.
    """
    success_count = 0
    failed_names = []
    was_cancelled = False
    total = len(selected_games)
    for idx, game_data in enumerate(selected_games):
        if cancelled.is_set():
            was_cancelled = True
            break
        if progress_cb is not None:
            progress_cb(idx, total, str(game_data.get("game_name", "game")))
        try:
            success, err = uninstall_game(
                game_data, remove_compatdata=False, remove_saves=False, remove_sls=False
            )
            if success:
                success_count += 1
            else:
                failed_names.append(f"{game_data.get('game_name')} ({err})")
        except Exception as e:
            failed_names.append(f"{game_data.get('game_name')} ({e})")
    return success_count, failed_names, was_cancelled


class LibraryActionsMixin:
    """Mixin combining Multi-Selection FAB, Batch Actions, and Game Operations."""

    def _dialog_parent(self):
        """The window a dialog raised by a library action should sit on.

        When the game-details window is open the action was started from it, so
        a dialog centred on the library window behind it can end up out of
        sight. The details window is a *preference*, never a requirement -
        library actions have to keep working with it closed - so this falls
        back to the library window itself.
        """
        return self._details_dialog or self

    # ─────────────────────────────────────────────────────────────────────────
    # 1. Toolbar menus & Selection Management
    # ─────────────────────────────────────────────────────────────────────────

    def _position_selection_fab(self) -> None:
        """No-op: the floating button was replaced by the inline toolbar.

        Kept so any pre-existing caller (resize/show hooks) stays safe.
        """
        return

    def _menu_anchor(self):
        """Widget a toolbar menu drops from (overflow ▸ bulk bar ▸ sort ▸ self)."""
        for name in ("overflow_button", "options_button", "selection_bar", "sort_button", "selection_fab"):
            widget = getattr(self, name, None)
            if widget is not None:
                return widget
        return self

    def _exec_toolbar_menu(self, menu: QMenu) -> None:
        """Exec `menu` below its anchor, right-aligned and clamped on-screen."""
        anchor = self._menu_anchor()
        if anchor is self:
            menu.exec()
            return
        menu.adjustSize()
        pos = anchor.mapToGlobal(anchor.rect().bottomLeft())
        pos.setX(max(10, pos.x() + anchor.width() - menu.sizeHint().width()))
        menu.exec(pos)

    def _show_fab_menu(self) -> None:
        """Show drop-up action menu for multi-selected games."""
        menu = QMenu(self)
        menu.setStyleSheet(
            f"""
            QMenu {{
                background-color: #1a1a20;
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 8px;
                padding: 6px;
            }}
            QMenu::item {{
                padding: 8px 24px;
                border-radius: 4px;
                font-size: 12px;
                color: #FFFFFF;
            }}
            QMenu::item:selected {{
                background-color: rgba(255, 255, 255, 0.12);
                color: {self.accent_color};
            }}
            QMenu::item:disabled {{
                color: rgba(255, 255, 255, 0.35);
            }}
            QMenu::separator {{
                height: 1px;
                background: rgba(255, 255, 255, 0.1);
                margin: 4px 8px;
            }}
            """
        )

        count = len(self._selected_appids)

        act_select_all = QAction("Select All", menu)
        act_select_all.setIcon(QIcon(str(Paths.icon("check.svg"))))
        act_select_all.triggered.connect(self._on_select_all_action_clicked)
        menu.addAction(act_select_all)

        menu.addSeparator()

        act_move_atom = QAction("Move to AT0-M", menu)
        act_move_atom.setIcon(QIcon(str(Paths.icon("archive.svg"))))
        act_move_atom.setEnabled(count > 0)
        act_move_atom.triggered.connect(self._on_move_to_atom_action_clicked)
        menu.addAction(act_move_atom)

        act_update = QAction("Update Selected", menu)
        act_update.setIcon(QIcon(str(Paths.icon("refresh.svg"))))
        act_update.setEnabled(count > 0)
        act_update.triggered.connect(self._on_update_action_clicked)
        menu.addAction(act_update)

        act_uninstall = QAction("Uninstall Selected", menu)
        act_uninstall.setIcon(QIcon(str(Paths.icon("delete_outline.svg"))))
        act_uninstall.setEnabled(count > 0)
        act_uninstall.triggered.connect(self._on_uninstall_action_clicked)
        menu.addAction(act_uninstall)

        menu.addSeparator()

        act_clear = QAction("Clear Selection", menu)
        act_clear.setIcon(QIcon(str(Paths.icon("restore.svg"))))
        act_clear.setEnabled(count > 0)
        act_clear.triggered.connect(self._on_clear_selection_clicked)
        menu.addAction(act_clear)

        act_exit = QAction("Exit Multi-Select", menu)
        act_exit.setIcon(QIcon(str(Paths.icon("close.svg"))))
        act_exit.triggered.connect(lambda: self._toggle_select_mode(False))
        menu.addAction(act_exit)

        self._exec_toolbar_menu(menu)

    def _close_fab_menu(self) -> None:
        pass

    def _on_fab_clicked(self) -> None:
        """Handle click on persistent bottom-right FAB button."""
        if self._select_mode:
            self._show_fab_menu()
        else:
            self._show_options_menu()

    def _show_options_menu(self) -> None:
        """Show the toolbar overflow menu: Multi-Select, Scan for LUA, Scan Libraries."""
        menu = QMenu(self)
        menu.setStyleSheet(
            f"""
            QMenu {{
                background-color: #1a1a20;
                color: #FFFFFF;
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 8px;
                padding: 6px;
            }}
            QMenu::item {{
                padding: 8px 20px;
                border-radius: 4px;
                font-size: 12px;
                color: #FFFFFF;
            }}
            QMenu::item:selected {{
                background-color: rgba(255, 255, 255, 0.12);
                color: {self.accent_color};
            }}
            QMenu::separator {{
                height: 1px;
                background: rgba(255, 255, 255, 0.1);
                margin: 4px 8px;
            }}
            """
        )

        select_text = "Exit Multi-Select" if self._select_mode else "Multi-Select"
        act_select = QAction(select_text, menu)
        act_select.triggered.connect(lambda: self._toggle_select_mode())
        menu.addAction(act_select)

        if self._select_mode:
            act_select_all = QAction("Select All", menu)
            act_select_all.setIcon(QIcon(str(Paths.icon("check.svg"))))
            act_select_all.triggered.connect(self._on_select_all_action_clicked)
            menu.addAction(act_select_all)

            act_clear = QAction("Clear Selection", menu)
            act_clear.setIcon(QIcon(str(Paths.icon("restore.svg"))))
            act_clear.setEnabled(len(getattr(self, "_selected_appids", ())) > 0)
            act_clear.triggered.connect(self._on_clear_selection_clicked)
            menu.addAction(act_clear)

        act_lua = QAction("Scan for LUA", menu)
        act_lua.setToolTip("Scan for user-provided .lua files in the cached_luas folder")
        act_lua.triggered.connect(self._on_scan_imports_clicked)
        menu.addAction(act_lua)

        act_scan = QAction("Scan Steam Libraries", menu)
        act_scan.setToolTip("Scan local Steam library folders for installed games")
        act_scan.triggered.connect(self._scan_for_games)
        menu.addAction(act_scan)

        self._exec_toolbar_menu(menu)

    def _toggle_select_mode(self, enabled: Optional[bool] = None) -> None:
        """Enable or disable multi-select mode."""
        if enabled is not None:
            self._select_mode = enabled
        elif hasattr(self, "select_mode_button") and self.sender() == self.select_mode_button:
            self._select_mode = self.select_mode_button.isChecked()
        else:
            self._select_mode = not self._select_mode

        if hasattr(self, "select_mode_button"):
            self.select_mode_button.setChecked(self._select_mode)
        if not self._select_mode:
            self._selected_appids.clear()

        self._update_selection_footer()
        self._refresh_game_list()

    def _update_selection_footer(self) -> None:
        """Sync the inline toolbar + contextual bulk bar with selection state."""
        count = len(getattr(self, "_selected_appids", ()))

        if hasattr(self, "select_mode_button") and self.select_mode_button:
            self.select_mode_button.setChecked(bool(self._select_mode))

        # Bulk actions only on selection: the bar exists in layout flow but
        # is visible solely while something is selected.
        selection_bar = getattr(self, "selection_bar", None)
        if selection_bar is not None:
            selection_bar.setVisible(self._select_mode and count > 0)
        if hasattr(self, "selection_count_label") and self.selection_count_label:
            self.selection_count_label.setText(f"{count} selected")

        # Legacy floating button, if a host still provides one.
        if hasattr(self, "selection_fab") and self.selection_fab:
            if self._select_mode and count > 0:
                self.selection_fab.setText(f"Actions ({count})  ▲")
            elif self._select_mode:
                self.selection_fab.setText("Select  ▲")
            else:
                self.selection_fab.setText("options")
            self.selection_fab.setVisible(True)
            self._position_selection_fab()

        if hasattr(self, "btn_move_atom") and self.btn_move_atom:
            self.btn_move_atom.setEnabled(count > 0)
        if hasattr(self, "btn_update") and self.btn_update:
            self.btn_update.setEnabled(count > 0)
            if count == 0:
                self.btn_update.setText("Update Selected")
        if hasattr(self, "btn_uninstall") and self.btn_uninstall:
            self.btn_uninstall.setEnabled(count > 0)
        if hasattr(self, "btn_clear") and self.btn_clear:
            self.btn_clear.setEnabled(count > 0)

    def _on_clear_selection_clicked(self) -> None:
        """Clear selection and close action menu."""
        self._clear_selection()
        self._close_fab_menu()

    def _clear_selection(self) -> None:
        """Clear all selections and refresh visual state."""
        self._selected_appids.clear()
        self._update_selection_footer()
        # Update all visible checkboxes
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            widget = self.games_list.itemWidget(item)
            if isinstance(widget, GameItemWidget):
                widget.set_selected(False)

    def _on_item_selected(self, item: QListWidgetItem) -> None:
        """Handle click on list item."""
        if self._refreshing or not item:
            return

        game_data = item.data(Qt.ItemDataRole.UserRole)
        if not game_data:
            return

        # Registered-but-not-downloaded AT0-M game: its own small dialog
        # (and kept out of batch selections, which act on installed files).
        if game_data.get("atom_pending"):
            if not self._select_mode and not self._dialog_open:
                self._show_pending_atom_dialog(game_data)
            return

        # Registered-but-not-downloaded ASSella game: its own dialog
        if game_data.get("assella_pending"):
            if not self._select_mode and not self._dialog_open:
                self._show_pending_assella_dialog(game_data)
            return

        # In select mode: toggle selection, don't open dialog.
        # Steam-catalogue rows are not bulk-actionable in any source view
        # (search included, where _active_tab may not say "steam").
        if self._select_mode:
            if game_is_steam_row(game_data, getattr(self, "_active_tab", "")):
                return
            appid = str(game_data.get("appid", "0"))
            if appid in self._selected_appids:
                self._selected_appids.discard(appid)
            else:
                self._selected_appids.add(appid)
            # Update checkbox visual on the widget
            widget = self.games_list.itemWidget(item)
            if isinstance(widget, GameItemWidget):
                widget.set_selected(appid in self._selected_appids)
            self._update_selection_footer()
            return

        if self._dialog_open:
            return

        # Steam-tab rows are catalogue entries, not ASSella installs. One click
        # opens the same action surface every other tab uses; the details page
        # is a destination inside it, not a hidden double-click side effect.
        if game_is_steam_row(game_data, getattr(self, "_active_tab", "")):
            self._show_steam_game_chooser(game_data)
            return

        # Debounce
        self._dialog_open = True
        QTimer.singleShot(500, lambda: setattr(self, "_dialog_open", False))

        self._show_game_details_dialog(game_data)

    def _show_pending_atom_dialog(self, game_data: dict) -> None:
        from ui.dialogs.atom_pending_dialog import AtomPendingDialog

        self._dialog_open = True
        try:
            dlg = AtomPendingDialog(game_data, self, getattr(self, "accent_color", "#a1c9fd"))
            dlg.exec()
            if dlg.removed:
                self._refresh_game_list()
        finally:
            self._dialog_open = False

    def _show_pending_assella_dialog(self, game_data: dict) -> None:
        from ui.dialogs.assella_pending_dialog import AssellaPendingDialog

        self._dialog_open = True
        try:
            dlg = AssellaPendingDialog(game_data, self, getattr(self, "accent_color", "#a1c9fd"))
            dlg.exec()
            if getattr(dlg, "removed", False):
                name = game_data.get("game_name") or f"App {game_data.get('appid')}"
                if hasattr(self, "info_label") and self.info_label:
                    self.info_label.setText(f"[OK] Removed {name} from AdditionalApps")
                self._refresh_game_list()
            elif getattr(dlg, "download_requested", False):
                from utils.dlc_helpers import is_dlc_only_mode
                if is_dlc_only_mode(str(game_data.get("appid", ""))):
                    self._handle_steam_tab_game_clicked(game_data)
                else:
                    self._fetch_game_manifest(game_data)
        finally:
            self._dialog_open = False

    def _show_steam_game_chooser(self, game_data: dict) -> None:
        """Open the Steam row's action popup (details / DLCs / store / SteamDB / folder).

        Every destination reuses an existing path: DLC setup goes through
        `_handle_steam_tab_game_clicked` so discovery, DepotSelectionDialog's
        DLC-only guard and the active manifest provider are unchanged.
        """
        if getattr(self, "_dialog_open", False) or getattr(self, "_closing", False):
            return

        appid = str(game_data.get("appid", "")).strip()
        if not appid or appid in ("0", "N/A", "unknown"):
            return

        install_path = str(game_data.get("install_path") or "").strip()
        resolved_loc = None
        if not install_path or not os.path.isdir(install_path) or not game_data.get("library_path"):
            try:
                from utils.game_modes import resolve_installed_game_location

                resolved_loc = resolve_installed_game_location(appid, game_data)
                if resolved_loc:
                    if not install_path or not os.path.isdir(install_path):
                        install_path = str(resolved_loc.get("install_path") or "")
                    game_data = dict(game_data)
                    if resolved_loc.get("install_path") and not game_data.get("install_path"):
                        game_data["install_path"] = resolved_loc["install_path"]
                    if resolved_loc.get("library_path") and not game_data.get("library_path"):
                        game_data["library_path"] = resolved_loc["library_path"]
            except Exception as e:
                logger.debug(f"[SteamTab] Install path resolution failed for {appid}: {e}")

        try:
            from utils.dlc_helpers import is_dlc_only_mode

            is_dlc_only = bool(
                game_data.get("is_dlc_only") or game_data.get("dlc_only")
            ) or is_dlc_only_mode(appid)
        except Exception as e:
            logger.debug(f"[SteamTab] DLC-only check failed for {appid}: {e}")
            is_dlc_only = bool(game_data.get("is_dlc_only") or game_data.get("dlc_only"))

        try:
            detected_mode = self._detect_configured_dlc_mode(appid)
        except Exception as e:
            logger.debug(f"[SteamTab] DLC mode detection failed for {appid}: {e}")
            detected_mode = None
        managed_by = {"assella": "Managed by ASSella", "native": "Managed by AT0-M"}.get(
            detected_mode or "", ""
        )

        from ui.dialogs.library.steam_game_chooser import (
            CHOICE_DLC,
            CHOICE_DETAILS,
            CHOICE_FOLDER,
            CHOICE_MOVE,
            CHOICE_STEAMDB,
            CHOICE_STORE,
            SteamGameChooserDialog,
        )

        self._dialog_open = True
        try:
            choice = SteamGameChooserDialog.ask(
                self,
                game_data,
                accent_color=getattr(self, "accent_color", "#a1c9fd"),
                install_path=install_path,
                is_dlc_only=is_dlc_only,
                managed_by=managed_by,
            )
            if choice == CHOICE_DETAILS:
                self._show_game_details_dialog(game_data)
            elif choice == CHOICE_MOVE:
                # Chooser scope is Steam-owned DLC configuration only: flip
                # the recorded DLC-config source, then rerun the normal
                # flow (it re-detects the recorded source). Do NOT use
                # migrate_game_to_atom / on_remove_from_vapor_clicked here;
                # those convert full installs (Game Details scope).
                target = {"assella": "native", "native": "assella"}.get(detected_mode or "")
                if target:
                    from utils.settings import get_settings

                    get_settings().setValue(f"dlc_mode_source/{appid}", target)
                    self._handle_steam_tab_game_clicked(game_data)
            elif choice == CHOICE_DLC:
                self._handle_steam_tab_game_clicked(game_data)
            elif choice == CHOICE_STORE:
                from PyQt6.QtCore import QUrl
                from PyQt6.QtGui import QDesktopServices

                QDesktopServices.openUrl(QUrl(f"https://store.steampowered.com/app/{appid}/"))
            elif choice == CHOICE_STEAMDB:
                from PyQt6.QtCore import QUrl
                from PyQt6.QtGui import QDesktopServices

                QDesktopServices.openUrl(QUrl(f"https://steamdb.info/app/{appid}/"))
            elif choice == CHOICE_FOLDER and install_path:
                self._open_folder(install_path)
        finally:
            self._dialog_open = False

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        """Handle double-click on game item.

        Steam rows deliberately do nothing here: the single click already opened
        the chooser, and a second, different action on double-click was the
        inconsistency this replaced.
        """
        if not item or getattr(self, "_batch_mode", False):
            return
        game_data = item.data(Qt.ItemDataRole.UserRole)
        if not game_data:
            return

        if game_is_steam_row(game_data, getattr(self, "_active_tab", "")):
            return
        self._on_item_selected(item)

    def _show_steam_loading_overlay(self, label: str) -> None:
        """Shows floating 3x3 pixel wavefront loading overlay on the library parent."""
        self._dismiss_steam_loading_overlay()
        try:
            from ui.widgets.pixel_loader_overlay import PixelLoadingOverlay
            parent = self._dialog_parent()
            accent = getattr(self, "accent_color", "#a1c9fd")
            self._steam_tab_loading_overlay = PixelLoadingOverlay(
                parent=parent,
                label=label,
                accent_color=accent,
            )
            self._steam_tab_loading_overlay.show_centered()
            QApplication.processEvents()
        except Exception as e:
            logger.debug(f"[SteamTab] Could not show loading overlay: {e}")

    def _dismiss_steam_loading_overlay(self) -> None:
        """Dismisses and cleans up the floating loading overlay if active."""
        overlay = getattr(self, "_steam_tab_loading_overlay", None)
        if overlay:
            try:
                overlay.close()
                overlay.deleteLater()
            except (RuntimeError, AttributeError) as exc:
                logger.debug(f"[SteamTab] Could not dismiss loading overlay: {exc}")
            self._steam_tab_loading_overlay = None

    def _handle_steam_tab_game_clicked(self, game_data: dict) -> None:
        """Handle click on an owned/installed Steam game:

        Checks if the game has DLCs (fastest path possible via local SQLite/manifests).
        Runs discovery in a background thread to prevent UI freezing.
        If DLCs exist, launches Depot Selection with DLC-only mode ON and locked,
        and storage locked to its existing installation path.
        """
        appid = str(game_data.get("appid", "")).strip()
        if not appid or appid in ("0", "N/A", "unknown"):
            return

        if not game_data.get("library_path") or not game_data.get("install_path"):
            try:
                from utils.game_modes import resolve_installed_game_location

                resolved_loc = resolve_installed_game_location(appid, game_data)
                if resolved_loc:
                    game_data = dict(game_data)
                    for _loc_k in ("install_path", "library_path", "install_dir", "appmanifest_path"):
                        if resolved_loc.get(_loc_k) and not game_data.get(_loc_k):
                            game_data[_loc_k] = resolved_loc[_loc_k]
            except Exception as e:
                logger.debug(f"[SteamTab] Pre-DLC install path lookup failed for {appid}: {e}")

        name = game_data.get("game_name", "this game")
        self._show_steam_loading_overlay(f"Discovering DLCs for {name}...")

        def _bg_discover(allow_store: bool = False):
            try:
                from utils.dlc_helpers import discover_dlc_depots, enrich_dlc_names_with_byparr_or_store
                from utils.kuroko.categories import Category, is_category_masked

                _settings = getattr(self, "settings", None)
                _live_masked = is_category_masked(
                    Category.LIVE_API, settings=_settings
                )
                _third_masked = is_category_masked(
                    Category.THIRD_PARTY, settings=_settings
                )
                _fetcher_kw = (
                    {"depot_info_fetcher": lambda _appid: None}
                    if _live_masked
                    else {}
                )
                disc = discover_dlc_depots(
                    appid, game_data.get("depots"), allow_store=allow_store,
                    **_fetcher_kw,
                )
                if disc and disc.catalog and not _third_masked:
                    try:
                        enriched_catalog = enrich_dlc_names_with_byparr_or_store(appid, disc.catalog)
                        disc = disc.__class__(
                            appid=disc.appid,
                            catalog=enriched_catalog,
                            depots=disc.depots,
                            sources=disc.sources,
                        )
                    except Exception as e_enr:
                        logger.debug(f"[DLCDiscovery] Catalog name enrichment error: {e_enr}")
            except Exception as exc:
                logger.warning(f"[DLCDiscovery] Background DLC discovery error: {exc}", exc_info=True)
                disc = None

            def _on_done():
                self._on_dlc_discovery_finished(appid, name, game_data, disc, allow_store)

            from utils.main_thread import post_to_main_thread

            post_to_main_thread(_on_done)

        self.executor.submit(_bg_discover, False)

    def _on_dlc_discovery_finished(
        self, appid: str, name: str, game_data: dict, discovery: Any, allow_store: bool
    ) -> None:
        from ui.dialogs.themed_message_box import ThemedMessageBox

        if not discovery or (not discovery.catalog and not discovery.depots):
            if not allow_store:
                self._dismiss_steam_loading_overlay()
                widen = ThemedMessageBox.question(
                    self,
                    "No DLC List Found",
                    f"Steam's package data lists no DLCs for {name}.\n\n"
                    "Look the DLC list up on the Steam Store instead? "
                    "That is a slower, wider list.",
                    ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                    ThemedMessageBox.StandardButton.No,
                )
                if widen != ThemedMessageBox.StandardButton.Yes:
                    return
                self._show_steam_loading_overlay(f"Discovering DLCs for {name} (Store lookup)...")

                def _bg_store_discover():
                    try:
                        from utils.dlc_helpers import discover_dlc_depots, enrich_dlc_names_with_byparr_or_store
                        from utils.kuroko.categories import Category, is_category_masked

                        _settings = getattr(self, "settings", None)
                        _third_masked = is_category_masked(
                            Category.THIRD_PARTY, settings=_settings
                        )
                        _live_masked = is_category_masked(
                            Category.LIVE_API, settings=_settings
                        )
                        _fetcher_kw = (
                            {"depot_info_fetcher": lambda _appid: None}
                            if _live_masked
                            else {}
                        )
                        disc = discover_dlc_depots(
                            appid, game_data.get("depots"),
                            allow_store=not _third_masked, **_fetcher_kw,
                        )
                        if disc and disc.catalog and not _third_masked:
                            try:
                                enriched_catalog = enrich_dlc_names_with_byparr_or_store(appid, disc.catalog)
                                disc = disc.__class__(
                                    appid=disc.appid,
                                    catalog=enriched_catalog,
                                    depots=disc.depots,
                                    sources=disc.sources,
                                )
                            except Exception as e_enr:
                                logger.debug(f"[DLCDiscovery] Catalog name enrichment error: {e_enr}")
                    except Exception as exc:
                        logger.warning(f"[DLCDiscovery] Store DLC discovery error: {exc}", exc_info=True)
                        disc = None

                    def _on_store_done():
                        self._on_dlc_discovery_finished(appid, name, game_data, disc, True)

                    from utils.main_thread import post_to_main_thread

                    post_to_main_thread(_on_store_done)

                self.executor.submit(_bg_store_discover)
                return

            self._dismiss_steam_loading_overlay()
            ThemedMessageBox.information(
                self,
                "No DLCs Detected",
                f"No downloadable DLCs were detected for {name}."
            )
            return

        self._dismiss_steam_loading_overlay()

        from utils.settings import get_settings
        from utils.plugin_manager import are_plugins_present
        settings = get_settings()

        # Check if game was already configured in a specific mode (memory detection)
        detected_mode = self._detect_configured_dlc_mode(appid, discovery)

        dlc_action = settings.value("at0m_default_dlc_action", "ask", type=str)
        if detected_mode:
            mode_choice = detected_mode
            logger.info(f"DLC configuration for {name} ({appid}) automatically routed to existing mode: {mode_choice}")
        elif dlc_action in ("native", "assella"):
            mode_choice = dlc_action
        else:
            mode_choice = "ask"

        # AT0-M is only offered when the same readiness guards standard games
        # pass are met. A remembered/default "native" that fails them falls
        # back to the chooser with AT0-M disabled and the reason shown.
        if mode_choice == "native":
            from utils.plugin_games import can_use_atom_mode
            atom_ok, atom_reason = can_use_atom_mode()
            if not atom_ok:
                logger.info(f"AT0-M DLC mode unavailable for {name} ({appid}): {atom_reason}")
                mode_choice = "ask"

        if mode_choice == "ask":
            from ui.dialogs.download_backend_dialog import (
                DownloadBackendDialog,
                BACKEND_CANCEL,
                BACKEND_ASSELLA,
                BACKEND_NATIVE_STEAM,
            )
            parent_widget = self if isinstance(self, QWidget) else getattr(self, "main_window", None)
            accent_color = getattr(self, "accent_color", "#6c5ce7")
            dlg = DownloadBackendDialog(
                parent=parent_widget,
                app_id=appid,
                game_name=name,
                accent_color=accent_color,
                mode="dlc",
                atom_guard=True,
            )
            dlg.exec()
            choice = dlg.get_choice()
            if choice == BACKEND_CANCEL:
                return
            mode_choice = "native" if choice == BACKEND_NATIVE_STEAM else "assella"

        if mode_choice == "native":
            if not discovery.has_sized_depots:
                catalog_dlcs = {
                    str(k): str(v)
                    for k, v in (discovery.catalog or {}).items()
                    if str(k).strip() and str(k).strip() != str(appid).strip()
                }
                dlc_count = len(catalog_dlcs)
                if not dlc_count:
                    ThemedMessageBox.information(
                        self,
                        "No DLCs Detected",
                        f"No downloadable or depot-less DLCs were found for {name}.",
                    )
                    return

                if dlc_count <= 63:
                    answer = ThemedMessageBox.question(
                        self,
                        "Depot-less DLCs Detected",
                        f"<b>{name}</b> has <b>{dlc_count}</b> DLC(s), but none of them require downloading content files.\n\n"
                        "SLSsteam will automatically unlock most depot-less games.\n\n"
                        f"Would you like ASSella to register these {dlc_count} DLC(s) into SLSsteam AdditionalApps?",
                        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                        ThemedMessageBox.StandardButton.Yes,
                    )
                    if answer != ThemedMessageBox.StandardButton.Yes:
                        return
                    self._register_depotless_dlcs_to_atom(appid, name, catalog_dlcs, mode="additional_apps")
                    return
                else:
                    from ui.dialogs.dlc_selection_checklist_dialog import (
                        HighDlcPromptDialog,
                        DlcSelectionChecklistDialog,
                    )
                    parent_widget = self if isinstance(self, QWidget) else getattr(self, "main_window", None)
                    accent_color = getattr(self, "accent_color", "#6c5ce7")
                    prompt_dlg = HighDlcPromptDialog(
                        parent=parent_widget,
                        app_id=appid,
                        game_name=name,
                        dlc_count=dlc_count,
                        accent_color=accent_color,
                    )
                    prompt_dlg.exec()
                    high_choice = prompt_dlg.get_choice()
                    if high_choice == "dlc_data":
                        self._register_depotless_dlcs_to_atom(appid, name, catalog_dlcs, mode="dlc_data")
                    elif high_choice == "manual":
                        chk_dlg = DlcSelectionChecklistDialog(
                            parent=parent_widget,
                            app_id=appid,
                            game_name=name,
                            catalog=catalog_dlcs,
                            accent_color=accent_color,
                        )
                        if chk_dlg.exec():
                            selected_dlcs = chk_dlg.get_selected_dlcs()
                            if not selected_dlcs:
                                ThemedMessageBox.information(self, "Nothing Selected", f"No DLCs were selected for {name}.")
                                return
                            sub_mode = "dlc_data" if len(selected_dlcs) >= 64 else "additional_apps"
                            self._register_depotless_dlcs_to_atom(appid, name, selected_dlcs, mode=sub_mode)
                    return
            else:
                # Sized DLC depots exist -> launch AT0-M depot selection flow
                self._show_steam_loading_overlay(f"Fetching manifest for {name}...")
                game_data_dlc = dict(game_data)
                game_data_dlc["_dlc_only"] = True
                game_data_dlc["_lock_dlc_only"] = True
                game_data_dlc["_lock_storage"] = True
                game_data_dlc["_is_atom_dlc"] = True
                game_data_dlc["_dlc_catalog"] = dict(discovery.catalog)
                game_data_dlc["_dlc_discovery"] = discovery
                self._fetch_game_manifest(game_data_dlc, is_verify=False)
                return

        # ASSella mode flow (the old way)
        if not discovery.has_sized_depots:
            answer = ThemedMessageBox.warning(
                self,
                "No Downloadable DLC Depots",
                f"{name} lists {len(discovery.catalog)} DLC(s), but none of them "
                "has a depot with real content to download.\n\n"
                "You can still turn on DLC mode so they count as owned, without "
                "downloading anything. Continue?",
                ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                ThemedMessageBox.StandardButton.No,
            )
            if answer != ThemedMessageBox.StandardButton.Yes:
                return

        self._show_steam_loading_overlay(f"Fetching manifest for {name}...")
        game_data_dlc = dict(game_data)
        game_data_dlc["_dlc_only"] = True
        game_data_dlc["_lock_dlc_only"] = True
        game_data_dlc["_lock_storage"] = True
        game_data_dlc["_dlc_catalog"] = dict(discovery.catalog)
        self._fetch_game_manifest(game_data_dlc, is_verify=False)

    def _register_depotless_dlcs_to_atom(
        self, appid: str, name: str, dlc_dict: Dict[str, str], mode: str = "additional_apps"
    ) -> bool:
        """Register depot-less DLCs to SLSsteam config (either AdditionalApps or DlcData) for an owned Steam game."""
        from PyQt6.QtWidgets import QWidget
        from utils.yaml_config_manager import get_user_config_path, remove_additional_app
        from utils.settings import get_settings
        from ui.dialogs.themed_message_box import ThemedMessageBox

        parent_widget = self if isinstance(self, QWidget) else getattr(self, "main_window", None)
        config_path = get_user_config_path()
        if not config_path or not config_path.exists():
            ThemedMessageBox.critical(parent_widget, "Config Error", "SLSsteam config.yaml could not be found.")
            return False

        try:
            if mode == "dlc_data":
                from utils.yaml.dlc import add_dlc_data_batch
                if not add_dlc_data_batch(config_path, appid, dlc_dict):
                    raise RuntimeError(f"Failed to write DlcData section into {config_path}")
            else:
                from utils.yaml.apps import add_additional_apps_batch
                apps_list = [(did, dname) for did, dname in dlc_dict.items()]
                add_additional_apps_batch(config_path, apps_list)

            # Strict DLC-only invariant: base game AppID must NEVER be in AdditionalApps
            remove_additional_app(config_path, appid)
            get_settings().setValue(f"dlc_only_mode/{appid}", True)
            get_settings().setValue(f"dlc_mode_source/{appid}", "native")

            # Record in plugin_library so AT0-M knows about this depotless setup
            try:
                from utils.plugin_games import load_plugin_library, save_plugin_library
                plib = load_plugin_library()
                rec = plib.get(appid, {})
                plib[appid] = {
                    **rec,
                    "name": name,
                    "appid": appid,
                    "is_atom": True,
                    "is_dlc_only": True,
                    "dlc_appids": sorted(set(rec.get("dlc_appids", [])) | set(dlc_dict.keys()), key=lambda x: int(x) if x.isdigit() else 0),
                }
                save_plugin_library(plib)
            except Exception as _plib_err:
                logger.debug(f"[Library] Error recording depotless AT0-M DLC setup in plugin_library: {_plib_err}")

            target_section = "DlcData" if mode == "dlc_data" else "AdditionalApps"
            ThemedMessageBox.information(
                parent_widget,
                "DLCs Registered",
                f"✓ Successfully registered {len(dlc_dict)} DLC(s) for '{name}' into SLSsteam {target_section}!\n\n"
                "Please restart Steam now so Steam client can unlock and recognize your DLCs.",
            )
            return True
        except Exception as exc:
            logger.error(f"[Library] Failed to register depot-less DLCs to AT0-M: {exc}", exc_info=True)
            ThemedMessageBox.critical(
                parent_widget, "Registration Error", f"Failed to register DLCs into SLSsteam config:\n\n{exc}"
            )
            return False

    def _detect_configured_dlc_mode(self, appid: str, discovery: Any = None) -> Optional[str]:
        """Detect whether a game's DLCs were already configured in AT0-M or ASSella mode.

        Returns:
            "native" for AT0-M mode,
            "assella" for ACCELA / ASSella mode,
            or None if unconfigured.

        Recorded source and ASSella-only evidence outrank shared-write
        heuristics: SLSsteam DlcData is written by BOTH modes, so it is
        only a last-resort legacy signal, never evidence against an
        explicit dlc_only_mode / dlc_mode_source record.
        """
        appid_str = str(appid).strip()
        if not appid_str:
            return None

        # 1. Check ASSella (ACCELA) mode via existing .depot file:
        # If a .depot file exists on disk with content, it was downloaded and managed
        # by ASSella (AT0-M deletes .depot on handoff and never writes one).
        try:
            from utils.helpers import get_base_path
            depot_file = Path(get_base_path()) / "depots" / f"{appid_str}.depot"
            if depot_file.exists() and depot_file.stat().st_size > 0:
                return "assella"
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking .depot file for {appid_str}: {e}")

        # 2. Check the mode recorded when the game's DLCs were configured.
        #    ASSella's config-only path also writes DlcData, so DlcData alone
        #    cannot tell the two modes apart; the recorded source can.
        try:
            from utils.settings import get_settings
            rec_mode = get_settings().value(f"dlc_mode_source/{appid_str}", "", type=str)
            if rec_mode in ("assella", "native"):
                return rec_mode
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking dlc_mode_source for {appid_str}: {e}")

        # 3. Check ASSella DLC-only mode setting (ASSella-only evidence;
        #    must outrank the DlcData heuristic below, which ASSella's
        #    own download path also writes).
        try:
            from utils.dlc_helpers import is_dlc_only_mode
            if is_dlc_only_mode(appid_str):
                return "assella"
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking is_dlc_only_mode for {appid_str}: {e}")

        # 4. Check AT0-M configuration in plugin_library. Only an explicit
        #    is_atom flag is native evidence; is_dlc_only / dlc_appids are
        #    written by shared DLC bookkeeping in both modes.
        try:
            from utils.plugin_games import load_plugin_library
            plugin_lib = load_plugin_library()
            p_rec = plugin_lib.get(appid_str, {})
            if p_rec.get("is_atom"):
                return "native"
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking plugin_library for {appid_str}: {e}")

        # 5. Check SLSsteam DlcData (written by AT0-M and by ASSella config-only):
        try:
            from utils.yaml_config_manager import get_user_config_path, get_dlc_data
            cfg_path = get_user_config_path()
            if cfg_path and cfg_path.exists():
                if get_dlc_data(cfg_path, appid_str):
                    return "native"
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking SLSsteam DlcData for {appid_str}: {e}")

        # 6. Fallback for depot-less DLCs already registered in AdditionalApps:
        # If there are NO sized content depots (depotless DLCs) and any DLC ID is in AdditionalApps:
        try:
            if discovery and not getattr(discovery, "has_sized_depots", True):
                from utils.yaml_config_manager import get_user_config_path, get_additional_apps
                cfg_path = get_user_config_path()
                if cfg_path and cfg_path.exists():
                    catalog = getattr(discovery, "catalog", {}) or {}
                    catalog_dlc_ids = {str(k).strip() for k in catalog.keys() if str(k).strip() != appid_str}
                    if catalog_dlc_ids:
                        add_apps = set(get_additional_apps(cfg_path))
                        if any(dlc_id in add_apps for dlc_id in catalog_dlc_ids):
                            return "native"
        except Exception as e:
            logger.debug(f"[DLCModeDetect] Error checking depotless AdditionalApps for {appid_str}: {e}")

        return None

    def _save_config_only_dlc_mode(self, appid: str, game_data: dict, depot_dialog) -> bool:
        """Record DLC mode for a game whose DLCs have no downloadable depot.

        The DLC names are written to the SLSsteam config so the game's DLCs
        count as owned, and the mode flag is set. Nothing is queued.
        """
        from ui.dialogs.themed_message_box import ThemedMessageBox

        appid_str = str(appid).strip()
        known: Dict[str, str] = {}
        getter = getattr(depot_dialog, "get_dlc_catalog", None)
        if callable(getter):
            try:
                known.update(getter() or {})
            except Exception:
                logger.debug("[Library] Could not read the dialog's DLC catalog", exc_info=True)
        for dlc_appid, dlc_name in (game_data.get("_dlc_catalog") or {}).items():
            dlc_appid = str(dlc_appid or "").strip()
            if dlc_appid.isdigit() and dlc_appid != appid_str:
                known.setdefault(dlc_appid, str(dlc_name or ""))

        # Only the depotless DLCs are recorded when nothing was ticked. A DLC
        # whose depots the user unticked was a deliberate exclusion.
        get_depotless = getattr(depot_dialog, "get_depotless_dlc_catalog", None)
        depotless = get_depotless() if callable(get_depotless) else None
        if isinstance(depotless, dict) and depotless:
            catalog = {
                str(k): str(v or known.get(str(k), ""))
                for k, v in depotless.items()
                if str(k).strip() != appid_str
            }
        else:
            catalog = {
                str(k): str(v)
                for k, v in known.items()
                if str(k).strip() != appid_str
            }

        name = game_data.get("game_name") or f"App {appid}"
        if not catalog:
            ThemedMessageBox.information(
                self,
                "Nothing Selected",
                f"No DLCs were selected for {name}, so nothing was changed.",
            )
            return False

        try:
            from utils.yaml.dlc import add_dlc_data_batch
            from utils.yaml_config_manager import get_user_config_path, remove_additional_app

            config_path = get_user_config_path()
            if not config_path:
                raise RuntimeError("SLSsteam config path could not be found")
            add_dlc_data_batch(config_path, appid, catalog)
            # Remove base game AppID from AdditionalApps (DLC-only mode invariant)
            remove_additional_app(config_path, appid)
        except Exception as exc:
            logger.warning("[Library] Could not save DLC mode for %s: %s", appid, exc)
            ThemedMessageBox.warning(
                self,
                "Could Not Save DLC Mode",
                f"The DLC list for {name} could not be written to the SLSsteam config.\n\n{exc}",
            )
            return False

        from utils.settings import get_settings

        get_settings().setValue(f"dlc_only_mode/{appid}", True)
        # Record the mode so detection does not mistake the DlcData entry this
        # path writes for an AT0-M setup.
        get_settings().setValue(f"dlc_mode_source/{appid}", "assella")
        ThemedMessageBox.information(
            self,
            "DLC Mode Saved",
            f"DLC mode is on for {name}. {len(catalog)} DLC(s) will be treated as owned.\n\n"
            "No download was queued because none of these DLCs has a downloadable depot.",
        )
        return True

    # ─────────────────────────────────────────────────────────────────────────
    # 2. Batch Operations (Update / Uninstall / Move to AT0-M / Enqueue)
    # ─────────────────────────────────────────────────────────────────────────

    def _on_select_all_action_clicked(self) -> None:
        """Toggle select all visible games in the current library tab."""
        from ui.dialogs.library.widgets import GameItemWidget

        visible_appids = set()
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            if not item or item.isHidden():
                continue
            game_data = item.data(Qt.ItemDataRole.UserRole)
            if not game_data:
                continue
            if (
                game_is_steam_row(game_data, getattr(self, "_active_tab", ""))
                or game_data.get("atom_pending")
                or game_data.get("assella_pending")
            ):
                continue
            aid = str(game_data.get("appid", "")).strip()
            if aid and aid not in ("0", "N/A", "unknown"):
                visible_appids.add(aid)

        if not visible_appids:
            return

        # Smart toggle: if all visible are selected, clear selection; else select all
        if visible_appids.issubset(self._selected_appids):
            self._selected_appids.difference_update(visible_appids)
        else:
            self._selected_appids.update(visible_appids)

        self._update_selection_footer()

        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            widget = self.games_list.itemWidget(item)
            if isinstance(widget, GameItemWidget):
                appid = getattr(widget, "appid", None) or str((getattr(widget, "game_data", None) or {}).get("appid", ""))
                widget.set_selected(appid in self._selected_appids)

    def _on_move_to_atom_action_clicked(self) -> None:
        """Handle Move Selected to AT0-M action."""
        self._close_fab_menu()
        self._batch_move_selected_to_atom()

    def _batch_move_selected_to_atom(self) -> None:
        """Verify eligibility, confirm, and execute batch move to AT0-M mode."""
        from utils.plugin_manager import are_plugins_present, is_plugin_check_bypassed
        from ui.dialogs.library.batch_migration_dialog import (
            BatchAtomMigrationConfirmDialog,
            BatchAtomMigrationWorker,
        )
        from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
        from utils.atom_migration_plan import MigrationSource, build_migration_plan

        from utils.plugin_games import can_use_atom_mode
        can_use, reason = can_use_atom_mode()
        if not can_use:
            ThemedMessageBox.warning(
                self._dialog_parent(),
                "AT0-M Mode Unavailable",
                f"AT0-M mode cannot be used yet:\n\n{reason}\n\n"
                "Please configure SLSsteam and deploy plugin support in Settings -> AT0-M.",
            )
            return

        if not self._selected_appids:
            ThemedMessageBox.information(
                self._dialog_parent(),
                "No Games Selected",
                "Please select one or more games to move to AT0-M mode.",
            )
            return

        selected_games = []
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            if not item:
                continue
            game_data = item.data(Qt.ItemDataRole.UserRole)
            if not game_data:
                continue
            if (
                item.isHidden()
                or game_is_steam_row(game_data, getattr(self, "_active_tab", ""))
                or game_data.get("atom_pending")
                or game_data.get("assella_pending")
            ):
                continue
            aid = str(game_data.get("appid", "")).strip()
            if aid in self._selected_appids:
                selected_games.append(game_data)

        if not selected_games:
            return

        plan = build_migration_plan(selected_games, source=MigrationSource.BATCH)
        eligible_games = plan.eligible_games
        skipped_games = plan.skipped_games

        # Show confirmation dialog
        dlg = BatchAtomMigrationConfirmDialog(
            eligible_games=eligible_games,
            skipped_games=skipped_games,
            accent_color=self.accent_color,
            parent=self._dialog_parent(),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or not eligible_games:
            return

        # Execute migration with ThemedProgressDialog and BatchAtomMigrationWorker
        progress_dlg = ThemedProgressDialog(
            f"Preparing to move {len(eligible_games)} game(s) to AT0-M...",
            "Cancel",
            0,
            len(eligible_games),
            self._dialog_parent(),
        )
        progress_dlg.setWindowModality(Qt.WindowModality.WindowModal)

        # Retain reference to worker on self to avoid garbage collection
        self._batch_atom_worker = BatchAtomMigrationWorker(eligible_games, parent=self)
        progress_dlg.canceled.connect(self._batch_atom_worker.cancel)

        def _on_worker_progress(cur, tot, name, msg):
            progress_dlg.setValue(cur)
            progress_dlg.setLabelText(f"[{cur}/{tot}] {name}\n{msg}")

        def _on_worker_finished(result):
            progress_dlg.close()
            migrated = result.get("migrated", [])
            failed = result.get("failed", [])
            acf_pending = result.get("acf_pending", [])

            # Update GameManager in-memory cache
            if self.game_manager and hasattr(self.game_manager, "games"):
                migrated_aids = {str(m["appid"]) for m in migrated}
                for g in self.game_manager.games:
                    aid = str(g.get("appid", "")).strip()
                    if aid in migrated_aids:
                        g["is_vapor"] = True
                        g["is_atom"] = True
                        g["is_plugin_game"] = True
                        g["source"] = "at0-m"
                        g["update_status"] = "at0m"
                if hasattr(self.game_manager, "games_cache") and self.game_manager.games_cache:
                    self.game_manager.games_cache.save(self.game_manager.games)

            self._clear_selection()
            self._refresh_game_list()

            n = len(migrated)
            parts = [f"Moved {n} game{'s' if n != 1 else ''} to AT0-M."]
            if failed:
                failed_str = "\n".join(f"• {f['name']}: {f.get('reason', 'Failed')}" for f in failed[:8])
                if len(failed) > 8:
                    failed_str += f"\n• ...and {len(failed) - 8} more."
                parts.append(f"Not moved (still ASSella installs):\n{failed_str}")
            if n:
                parts.append("Next: restart Steam. It verifies the existing files and adds the games to your library.")
            (ThemedMessageBox.warning if failed else ThemedMessageBox.information)(
                self._dialog_parent(),
                "Move to AT0-M Finished" if failed else "Moved to AT0-M",
                "\n\n".join(parts),
            )

            markers_retained = result.get("markers_retained", [])
            if markers_retained:
                retained_str = "\n".join(
                    f"• {m['name']}: {m.get('reason', 'marker kept for retry')}"
                    for m in markers_retained[:8]
                )
                if len(markers_retained) > 8:
                    retained_str += f"\n• ...and {len(markers_retained) - 8} more."
                ThemedMessageBox.warning(
                    self._dialog_parent(),
                    "ASSella Markers Left In Place",
                    "Markers were retained where the migration did not finish safely, "
                    "so those games can be retried:\n\n"
                    f"{retained_str}",
                )

            if acf_pending:
                pending_str = "\n".join(f"• {p['name']}" for p in acf_pending[:8])
                if len(acf_pending) > 8:
                    pending_str += f"\n• ...and {len(acf_pending) - 8} more."
                ThemedMessageBox.warning(
                    self._dialog_parent(),
                    "Steam Manifest Adoption Deferred",
                    "Steam is running, so the appmanifest files were left untouched "
                    "(Steam rewrites them on exit and would discard the change).\n\n"
                    f"Close Steam and run the migration again for these games:\n{pending_str}",
                )

            # Depots that were not mounted must be reported: the user asked
            # for the whole game, and a depot missing from AdditionalDepots
            # means missing content for that game.
            #   - no decryption key  -> Steam would report DepotWithoutKey
            #   - refused by the config editor -> the depot is a registered
            #     app or otherwise cannot be mounted under this game
            #   - outside the user's saved depot scope -> the user never
            #     selected it, so it is not part of this install
            skipped: List[Tuple[str, str, List[str]]] = []
            for m in migrated:
                name = m.get("name") or m.get("appid", "")
                if m.get("excluded_depots"):
                    skipped.append((name, "no decryption key", list(m["excluded_depots"])))
                if m.get("unmounted_depots"):
                    skipped.append((name, "not mounted by SLSsteam", list(m["unmounted_depots"])))
                if m.get("excluded_out_of_scope"):
                    skipped.append(
                        (name, "outside the selected depot scope", list(m["excluded_out_of_scope"]))
                    )
            if skipped:
                lines = []
                for name, reason, deps in skipped[:8]:
                    lines.append(f"• {name} ({reason}): {', '.join(str(d) for d in deps)}")
                if len(skipped) > 8:
                    lines.append(f"• ...and {len(skipped) - 8} more.")
                skipped_str = "\n".join(lines)
                ThemedMessageBox.warning(
                    self._dialog_parent(),
                    "Depots Not Mounted",
                    "Some depots of these games were not mounted in SLSsteam, so "
                    "that content is not served for them:\n\n"
                    f"{skipped_str}",
                )

        self._batch_atom_worker.progress.connect(_on_worker_progress)
        self._batch_atom_worker.finished.connect(_on_worker_finished)
        progress_dlg.show()
        self._batch_atom_worker.start()

    def _on_update_action_clicked(self) -> None:
        self._close_fab_menu()
        self._on_queue_selected()

    def _on_uninstall_action_clicked(self) -> None:
        self._close_fab_menu()
        self._on_uninstall_selected()

    def _on_uninstall_selected(self) -> None:
        """Batch uninstall all selected games."""
        if not self._selected_appids:
            return

        # One batch at a time: a second invocation while a run is in
        # flight must not prompt again or start a duplicate job.
        _runner = getattr(self, "_batch_uninstall_runner", None)
        if _runner is not None and _runner.is_running():
            return

        # Gather game data for selected appids
        selected_games = []
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            if not item:
                continue
            game_data = item.data(Qt.ItemDataRole.UserRole)
            if not game_data:
                continue
            if (
                item.isHidden()
                or game_is_steam_row(game_data, getattr(self, "_active_tab", ""))
                or game_data.get("atom_pending")
                or game_data.get("assella_pending")
            ):
                continue
            appid = str(game_data.get("appid", "0"))
            if appid in self._selected_appids:
                selected_games.append(game_data)

        if not selected_games:
            return

        game_names_str = "\n".join(f"\u2022 {g.get('game_name', 'Unknown')}" for g in selected_games[:10])
        if len(selected_games) > 10:
            game_names_str += f"\n\u2022 ...and {len(selected_games) - 10} more."

        confirm_msg = (
            f"Are you sure you want to uninstall the following {len(selected_games)} games?\n\n"
            f"{game_names_str}\n\n"
            "This will delete all files in the game directories and their Steam .acf files!"
        )

        reply = ThemedMessageBox.question(
            self,
            "Confirm Batch Uninstall",
            confirm_msg,
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No
        )
        if reply != ThemedMessageBox.StandardButton.Yes:
            return

        # Run the sequential uninstall off the GUI thread on a runner
        # retained by this widget (bounded, terminate-free shutdown via
        # TaskRunner). Progress, the summary and the refresh stay here.
        runner = getattr(self, "_batch_uninstall_runner", None)
        if runner is None:
            runner = TaskRunner(self)
            self._batch_uninstall_runner = runner

        if getattr(self, "_batch_uninstall_close_watcher", None) is None:
            watcher = _OwnerCloseWatcher(
                self, "_batch_uninstall_closed", cancel_attr="_batch_uninstall_cancel"
            )
            self._batch_uninstall_close_watcher = watcher
            self.installEventFilter(watcher)
        self._batch_uninstall_closed = False

        # Snapshot plain dicts so the worker never reads list-item data
        # that a GUI refresh may replace while it runs.
        games_snapshot = [dict(g) for g in selected_games]
        uninstall_game = self.game_manager.uninstall_game
        cancelled = threading.Event()
        self._batch_uninstall_cancel = cancelled

        progress = ThemedProgressDialog("Uninstalling games...", "Cancel", 0, len(games_snapshot), self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        state = {"settled": False}
        progress.canceled.connect(cancelled.set)

        def _paint(idx, total, name):
            from PyQt6 import sip

            if state["settled"] or cancelled.is_set():
                return
            if getattr(self, "_batch_uninstall_closed", False):
                return
            if sip.isdeleted(self) or sip.isdeleted(progress):
                return
            progress.setLabelText(f"Uninstalling {name}...")
            progress.setValue(idx)

        def _worker():
            return _run_batch_uninstall(
                games_snapshot,
                uninstall_game,
                cancelled,
                progress_cb=lambda idx, total, name: post_to_main_thread(_paint, idx, total, name),
            )

        def _settle():
            from PyQt6 import sip

            if state["settled"]:
                return
            state["settled"] = True
            if not sip.isdeleted(progress):
                progress.setValue(len(games_snapshot))
                progress.close()

        def _done(result):
            from PyQt6 import sip

            _settle()
            if sip.isdeleted(self) or getattr(self, "_batch_uninstall_closed", False):
                return
            success_count, failed_names, _was_cancelled = result

            # Exit select mode and refresh list
            self._toggle_select_mode(False)
            self._refresh_game_list()

            if failed_names:
                failed_str = "\n".join(failed_names[:10])
                if len(failed_names) > 10:
                    failed_str += f"\n\u2022 ...and {len(failed_names) - 10} more."
                ThemedMessageBox.warning(
                    self,
                    "Uninstall Summary",
                    f"Successfully uninstalled {success_count} games.\n\n"
                    f"Failed to uninstall:\n{failed_str}"
                )
            else:
                ThemedMessageBox.information(
                    self,
                    "Uninstall Complete",
                    f"Successfully uninstalled all {success_count} selected games."
                )

        def _failed(error):
            from PyQt6 import sip

            _settle()
            if sip.isdeleted(self) or getattr(self, "_batch_uninstall_closed", False):
                return
            _exc_type, exc, _tb = error
            logger.error(f"[Library] Batch uninstall stopped unexpectedly: {exc}")
            ThemedMessageBox.critical(
                self,
                "Uninstall Failed",
                f"The batch uninstall stopped unexpectedly:\n{exc}",
            )

        progress.show()
        runner.run(_worker, on_finished=_done, on_error=_failed)

    def _on_queue_selected(self) -> None:
        """Directly enqueue selected games without any intermediate dialog."""
        if not self._selected_appids:
            return

        # Gather game data for selected appids
        selected_games = []
        for i in range(self.games_list.count()):
            item = self.games_list.item(i)
            if not item:
                continue
            game_data = item.data(Qt.ItemDataRole.UserRole)
            if not game_data:
                continue
            if (
                item.isHidden()
                or game_is_steam_row(game_data, getattr(self, "_active_tab", ""))
                or game_data.get("atom_pending")
                or game_data.get("assella_pending")
            ):
                continue
            appid = str(game_data.get("appid", "0"))
            if appid in self._selected_appids:
                selected_games.append(game_data)

        if not selected_games:
            return

        # Disable the action so it can't be double-clicked
        if getattr(self, "selection_fab", None):
            self.selection_fab.setEnabled(False)
            self.selection_fab.setText("Queueing...")
        if getattr(self, "btn_update", None):
            self.btn_update.setEnabled(False)
            self.btn_update.setText("Queueing...")
        self.info_label.setText(f"Queueing {len(selected_games)} game(s)...")

        # Exit select mode immediately
        self._toggle_select_mode(False)

        # Run the heavy work (zip parse + depot resolve) off the main thread
        threading.Thread(
            target=self._enqueue_games_background,
            args=(selected_games,),
            daemon=True
        ).start()

    def _enqueue_games_background(self, selected_games: list) -> None:
        """Background thread: enqueue each game using the normal download+depot flow."""
        queued_count = 0
        total = len(selected_games)
        for i, game_data in enumerate(selected_games):
            appid = str(game_data.get("appid", "0"))
            if appid in ("0", "N/A", "unknown"):
                logger.warning(f"Skipping batch queue for game with invalid appid: {game_data.get('game_name')}")
                continue
            try:
                success = self._enqueue_single_game(game_data)
                if success:
                    queued_count += 1
            except Exception as e:
                logger.error(f"Batch queue failed for {game_data.get('game_name')}: {e}", exc_info=True)

        # Update UI back on main thread
        QMetaObject.invokeMethod(
            self,
            "_on_enqueue_finished",
            Qt.ConnectionType.QueuedConnection,
            Q_ARG(int, queued_count),
            Q_ARG(int, total),
        )

    @pyqtSlot(int, int)
    def _on_enqueue_finished(self, queued_count: int, total: int) -> None:
        """Called on main thread after background enqueueing is done."""
        if queued_count > 0:
            self.info_label.setText(f"\u2713 Queued {queued_count} of {total} game(s) \u2014 downloads starting.")
        else:
            self.info_label.setText("Nothing queued. Check App IDs are valid.")

    def _resolve_depot_selection(
        self,
        appid: str,
        depots: dict,
        parsed_data: dict,
        installed_depots: object = None,
        is_verify: bool = False,
        is_dlc_only: bool = False,
    ) -> DepotSelection:
        """Decide which depots to use for a game, reusing the cached choice when valid.

        Every download path funnels through here so that "should we ask the
        user?" is decided in exactly one place. The rules:

        * If smart selection is on, the app's last choice is reused as long as
          no depot has appeared that was not in that choice's snapshot.
        * Cached choices are filtered against every depot that is actually
          fetchable: the parsed depots plus depots the provider was missing that we
          recovered, so a newly available DLC depot is not silently dropped.
        * A verify or DLC-only action always puts the dialog in front of the user.
        """
        from utils.settings import get_settings

        settings = get_settings()
        smart_active = settings.value("smart_depot_selection", True, type=bool)
        auto_skip_setting = settings.value("auto_skip_single_choice", True, type=bool)
        selection = load_depot_selection(appid, settings)

        selected_depots: Optional[List[str]] = None
        cached_selected: Optional[List[str]] = None
        should_prompt = True

        saved = parsed_data.get("_smart_saved_depots")
        if saved and not is_dlc_only and not is_verify:
            discovered = set(parsed_data.get("_smart_discovered") or [])
            review = bool(discovered.difference(selection.all_available)) or not smart_active
            return DepotSelection(
                selected_depots=None if review else list(saved), cached_selected=list(saved),
                should_prompt=review, auto_skip=not review,
            )

        if selection.selected and not is_dlc_only:
            cached_selected = list(selection.selected)
            has_new_depot = any(str(d) not in selection.all_available for d in depots)
            if smart_active and not has_new_depot and not is_verify:
                available = set(depots) | set((parsed_data.get("missing_depots_info") or {}).keys())
                selected_depots = [d for d in cached_selected if d in available]
                should_prompt = False
                logger.info(f"Smart selection active. Reusing cached depots for {appid}: {selected_depots}")

        if not cached_selected and isinstance(installed_depots, list) and not is_dlc_only:
            cached_selected = [str(d) for d in installed_depots]

        # A verify or DLC-only action must always show the dialog, overriding the cache reuse above.
        if is_verify or is_dlc_only:
            should_prompt = True

        # A single depot with auto-skip needs no dialog, but never for a verify or dlc-only.
        auto_skip = bool(auto_skip_setting and len(depots) == 1 and not is_verify and not is_dlc_only)
        if auto_skip:
            selected_depots = list(depots.keys())

        return DepotSelection(
            selected_depots=selected_depots,
            cached_selected=cached_selected,
            should_prompt=should_prompt,
            auto_skip=auto_skip,
        )

    def _enqueue_single_game(self, game_data: dict) -> bool:
        """Enqueue a single game through the manifest fetch + depot selection flow."""
        try:
            appid = str(game_data.get("appid", "0"))
            name = game_data.get("game_name", "Unknown")
            update_status = game_data.get("update_status")

            from core import morrenus_api as _api
            from utils.settings import get_settings
            settings = get_settings()

            branch = _api.get_selected_branch(appid)

            # Check local cache first
            local_path = None
            fpath = _api.get_manifest_zip_path(appid, branch)
            is_fresh = self._is_manifest_fresh(appid, branch)

            branch_bid = str(settings.value(f"last_checked_branch_buildid/{appid}", "")).strip()
            local_bid = str(game_data.get("buildid") or "").strip()
            bid_outdated = False
            if branch_bid and local_bid and branch_bid not in ("", "0") and local_bid not in ("", "0", "Unknown"):
                try:
                    bid_outdated = int(branch_bid) > int(local_bid)
                except (ValueError, TypeError):
                    bid_outdated = False

            if fpath.exists() and not bid_outdated and (update_status != "update_available" or is_fresh):
                local_path = str(fpath)

            if not local_path:
                # Download manifest
                fpath, error = _api.download_manifest(appid, branch=branch)
                if error or not fpath:
                    logger.warning(f"Batch queue: manifest download failed for {name} (branch={branch}): {error}")
                    return False
                local_path = str(fpath)
                self._mark_manifest_fresh(appid, branch)

            # Parse for depots
            from core.tasks.process_zip_task import ProcessZipTask

            zip_task = ProcessZipTask()
            parsed_data = zip_task.run(local_path)

            metadata = {
                "appid": appid,
                "library_path": game_data.get("library_path"),
                "install_path": game_data.get("install_path"),
                "game_name": name,
                "branch": branch,
            }

            if parsed_data and parsed_data.get("depots"):
                from ui.dialogs.depotselection import DepotSelectionDialog
                depots = parsed_data.get("depots")

                selection = self._resolve_depot_selection(
                    appid=appid,
                    depots=depots,
                    parsed_data=parsed_data,
                    installed_depots=game_data.get("installed_depots"),
                    is_verify=bool(game_data.get("_is_verify")),
                )
                selected_depots = selection.selected_depots
                cached_selected = selection.cached_selected

                if selection.should_prompt and not selection.auto_skip:
                    result_holder = [None]
                    storage_holder = [None]
                    done_event = threading.Event()

                    def _show_depot_dialog():
                        try:
                            parent_widget = self if isinstance(self, QWidget) else getattr(self, "main_window", None)
                            _dialog_targets = _job_manifest_targets(parsed_data, game_data)
                            depot_dialog = DepotSelectionDialog(
                                parsed_data["appid"],
                                parsed_data.get("game_name", name),
                                depots,
                                parsed_data.get("header_url"),
                                parent_widget,
                                branch=_dialog_targets["branch"],
                                branches=parsed_data.get("branches") or game_data.get("branches"),
                                require_proxy=bool(
                                    parsed_data.get("_require_proxy")
                                    or game_data.get("_require_proxy")
                                ),
                                manifest_targets=_dialog_targets,
                                selected_depots=cached_selected,
                                is_single_depot=(len(depots) == 1),
                                missing_hubcap_depots=parsed_data.get("missing_depots_from_hubcap"),
                                missing_depots_info=parsed_data.get("missing_depots_info"),
                                refetched_depots=game_data.get("_recovered_depot_ids") or parsed_data.get("refetched_depots"),
                                current_build_id=str(_dialog_targets.get("build_id") or ("" if _dialog_targets.get("require_proxy") else (parsed_data.get("buildid") or game_data.get("buildid") or ""))).strip(),
                                library_path=game_data.get("library_path") or game_data.get("install_path"),
                                lock_storage=True,
                                editions=parsed_data.get("editions") or game_data.get("editions"),
                                operation=_library_depot_operation(
                                    game_data, is_verify=bool(game_data.get("_is_verify"))
                                ),
                            )
                            if depot_dialog.exec():
                                result_holder[0] = depot_dialog.get_selected_depots()
                                storage_holder[0] = depot_dialog.get_selected_storage()
                        finally:
                            done_event.set()

                    QMetaObject.invokeMethod(
                        self,
                        "_run_on_main_thread",
                        Qt.ConnectionType.QueuedConnection,
                        Q_ARG(object, _show_depot_dialog),
                    )
                    done_event.wait(timeout=120)
                    selected_depots = result_holder[0]
                    if storage_holder[0]:
                        metadata["library_path"] = storage_holder[0]

                if not selected_depots:
                    logger.info(f"Batch queue: user cancelled depot selection for {name}")
                    return False

                metadata["selected_depots_list"] = selected_depots
                save_depot_selection(appid, selected_depots, depots, settings)

            self.main_window.job_queue.add_job(local_path, metadata)
            logger.info(f"Batch queued: {name} (appid={appid})")
            return True

        except Exception as e:
            logger.error(f"Batch queue failed for {game_data.get('game_name')}: {e}", exc_info=True)
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # 3. Context Menu & Game Operations
    # ─────────────────────────────────────────────────────────────────────────

    def _show_games_list_context_menu(self, pos) -> None:
        """Show context menu for a game item."""
        item = self.games_list.itemAt(pos)
        if not item:
            return

        game_data = item.data(Qt.ItemDataRole.UserRole)
        if not game_data:
            return
        if game_data.get("atom_pending"):
            self._show_pending_atom_dialog(game_data)
            return
        if game_data.get("assella_pending"):
            self._show_pending_assella_dialog(game_data)
            return

        # Steam rows use the same action popup as a single click; right-click no
        # longer grows its own menu with a different (and broken) folder action.
        if game_is_steam_row(game_data, getattr(self, "_active_tab", "")):
            self._show_steam_game_chooser(game_data)
            return

        menu = QMenu(self)
        from utils.dlc_helpers import is_dlc_only_mode
        if is_dlc_only_mode(str(game_data.get("appid", ""))):
            dlc_action = QAction("Configure DLCs", self)
            dlc_action.triggered.connect(lambda: self._handle_steam_tab_game_clicked(game_data))
            menu.addAction(dlc_action)
        menu.setStyleSheet(
            f"""
            QMenu {{
                background-color: #111111;
                color: #FFFFFF;
                border: 1px solid #333333;
            }}
            QMenu::item:selected {{
                background-color: {self.accent_color};
                color: #000000;
            }}
            """
        )

        is_vapor_mode = bool(
            game_data.get("is_atom")
            or game_data.get("is_vapor")
            or game_data.get("is_plugin_game")
            or game_data.get("update_status") in ("vapor", "at0m", "at0-m")
            or game_data.get("source") in ("Vapor", "at0-m", "AT0-M")
        )

        verify_action = QAction("Verify Game Files", self)
        verify_action.triggered.connect(lambda: self._fetch_game_manifest(dict(game_data, _is_verify=True), is_verify=True))
        if is_vapor_mode:
            verify_action.setEnabled(False)
        menu.addAction(verify_action)

        open_folder_action = QAction("Open Install Folder", self)
        install_path = game_data.get("install_path")
        if not install_path or not os.path.isdir(install_path):
            if is_vapor_mode or game_data.get("is_atom"):
                from utils.plugin_games import get_atom_game_install_path
                resolved_p = get_atom_game_install_path(str(game_data.get("appid")))
                if resolved_p:
                    install_path = resolved_p
                    game_data["install_path"] = resolved_p
        open_folder_action.triggered.connect(lambda: self._open_folder(game_data.get("install_path") or install_path))
        menu.addAction(open_folder_action)

        reset_depots_action = QAction("Reset Depot Selection", self)
        reset_depots_action.triggered.connect(lambda: self._reset_depot_selection(game_data))
        if is_vapor_mode:
            reset_depots_action.setEnabled(False)
        menu.addAction(reset_depots_action)

        uninstall_action = QAction("Uninstall Game", self)
        uninstall_action.triggered.connect(lambda: self._uninstall_game(game_data, None, {}))
        if is_vapor_mode:
            uninstall_action.setEnabled(False)
        menu.addAction(uninstall_action)

        menu.exec(self.games_list.mapToGlobal(pos))

    @staticmethod
    def _open_folder(path: str) -> None:
        if not path or not os.path.exists(path):
            return
        try:
            if platform.system() == "Windows":
                os.startfile(path)
            elif platform.system() == "Darwin":
                subprocess.call(["open", path])
            else:
                subprocess.call(["xdg-open", path])
        except OSError as e:
            logger.warning(f"[Library] Could not open the game folder: {e}")

    def _confirm_action(self, title: str, message: str) -> bool:
        reply = ThemedMessageBox.question(
            self,
            title,
            message,
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
        )
        return reply == ThemedMessageBox.StandardButton.Yes

    def _uninstall_game(self, game_data: dict, dialog: QDialog = None, opts: dict = None) -> None:
        if not self.game_manager:
            return

        opts = opts or {}
        parent = dialog if dialog else self
        c_wipe_sls_only = opts.get("wipe_sls_only", False)
        game_name = game_data.get("game_name", "this game")

        is_dlc_only = False
        appid = str(game_data.get("appid", "0"))
        if appid and appid not in ("0", "N/A", "unknown"):
            from utils.dlc_helpers import is_dlc_only_mode
            is_dlc_only = (
                is_dlc_only_mode(appid)
                or bool(game_data.get("dlc_only"))
                or bool(game_data.get("is_dlc_only"))
            )
            if not is_dlc_only:
                try:
                    from utils.plugin_games import get_plugin_game
                    prec = get_plugin_game(appid, active_only=False)
                    if prec and prec.get("dlc_only"):
                        is_dlc_only = True
                except Exception as e:
                    logger.debug(f"[LibraryActions] Could not check plugin game for DLC-only mode: {e}")

        c_data = opts.get("compat", False)
        c_saves = opts.get("saves", False)
        c_wipe_sls = opts.get("wipe_sls", False)
        c_delete_files = opts.get("delete_files", True)
        c_shortcuts = opts.get("shortcuts", True)

        if not opts:
            from ui.dialogs.uninstall_confirm_dialog import UninstallConfirmDialog
            dlg = UninstallConfirmDialog(parent, game_data=game_data)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return

            c_wipe_sls_only = dlg.should_wipe_sls_only()
            c_delete_files = dlg.should_delete_game_files()
            c_data = dlg.should_wipe_prefix()
            c_saves = dlg.should_remove_saves()
            c_wipe_sls = dlg.should_remove_sls()
            c_shortcuts = dlg.should_remove_shortcuts()

            target_dlc_ids = dlg.get_target_dlc_ids()
            if target_dlc_ids is not None:
                game_data = dict(game_data)
                game_data["_dlc_uninstall_ids"] = target_dlc_ids

            if dlg.compatdata_path:
                game_data = dict(game_data)
                game_data["_resolved_compatdata"] = dlg.compatdata_path

            if c_wipe_sls_only:
                progress_title = "Removing integrations..."
            elif is_dlc_only:
                progress_title = "Uninstalling DLC..."
            else:
                progress_title = "Uninstalling game..."

        elif c_wipe_sls_only:
            # Fallback path resolution for AT0-M titles when invoked directly via opts
            install_path = game_data.get("install_path")
            if not install_path or not os.path.exists(install_path):
                try:
                    from utils.plugin_games import get_atom_game_install_info
                    atom_info = get_atom_game_install_info(appid)
                    if atom_info:
                        install_path = atom_info.get("common_path") or atom_info.get("install_path")
                except Exception as e:
                    logger.debug(f"[LibraryActions] Could not resolve AT0-M install info: {e}")

            compatdata_path = None
            if platform.system() == "Linux" and appid and appid not in ("0", "N/A", "unknown"):
                try:
                    from core.steam_helpers import get_steam_libraries
                    for lib in get_steam_libraries() or []:
                        cp = os.path.join(lib, "steamapps", "compatdata", appid)
                        if os.path.exists(cp):
                            compatdata_path = cp
                            break
                except Exception as e:
                    logger.debug(f"[LibraryActions] Error checking compatdata: {e}")

            confirm_title = "Take away my sins"
            confirm_msg = (
                f"Are you sure you want to remove SLS integrations for '{game_name}'?\n\n"
                "[Will Be Removed]\n"
                "• SLSsteam configuration entries (AdditionalApps, Depots, DecryptionKeys)\n"
                "• AT0-M plugin library registration\n"
                "• ASSella markers (.assella, .DepotDownloader) and tracking metadata\n"
                "• Injected proxy DLLs (EOS & Goldberg restored to genuine binaries)\n\n"
                "[Will Be Preserved]\n"
                f"• Game directory: {install_path or 'Intact'} (100% intact)\n"
                "• Steam app manifest: Adopted natively (StateFlags=6)\n"
            )
            if compatdata_path:
                confirm_msg += f"• Proton prefix (Windows saves): {compatdata_path}\n"
            else:
                confirm_msg += "• Proton prefix: Intact / not modified\n"
            confirm_msg += "• Steam Cloud saves & achievements (intact)\n"
            progress_title = "Removing integrations..."

            if not opts.get("skip_confirm"):
                reply = ThemedMessageBox.question(
                    parent,
                    confirm_title,
                    confirm_msg,
                    ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                )
                if reply != ThemedMessageBox.StandardButton.Yes:
                    return
            c_wipe_sls = opts.get("wipe_sls", False)

        elif opts.get("from_advanced"):
            c_data = opts.get("compat", False)
            c_saves = opts.get("saves", False)
            c_wipe_sls = opts.get("wipe_sls", True)
            c_delete_files = opts.get("delete_files", True)
            c_shortcuts = opts.get("shortcuts", True)
            progress_title = "Uninstalling DLC..." if is_dlc_only else "Uninstalling game..."
        else:
            c_wipe_sls = True
            progress_title = "Uninstalling DLC..." if is_dlc_only else "Uninstalling game..."

        self._uninstall_progress_dialog = ThemedProgressDialog(
            progress_title, None, 0, 0, parent
        )
        self._uninstall_progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self._uninstall_progress_dialog.show()

        self.executor.submit(
            self._uninstall_game_async,
            game_data,
            c_data,
            c_saves,
            c_wipe_sls,
            c_wipe_sls_only,
            c_delete_files,
            c_shortcuts,
        )

    def _uninstall_game_async(
        self,
        game_data: dict,
        c_data: bool,
        c_saves: bool,
        c_wipe_sls: bool = False,
        c_wipe_sls_only: bool = False,
        remove_game_files: bool = True,
        remove_shortcuts: bool = True,
    ) -> None:
        """Background task to uninstall game."""
        try:
            self._last_uninstall_summary = None
            if c_wipe_sls_only:
                success, err, summary = self._wipe_sls_only(game_data)
                self._last_uninstall_summary = summary
                self.last_wipe_summary = summary
                if success and self.game_manager:
                    appid = str(game_data.get("appid", ""))
                    if appid:
                        self.game_manager.remove_game(appid)
            else:
                success, err = self.game_manager.uninstall_game(
                    game_data,
                    remove_compatdata=c_data,
                    remove_saves=c_saves,
                    remove_sls=c_wipe_sls,
                    remove_game_files=remove_game_files,
                    remove_shortcuts=remove_shortcuts,
                )
                self._last_uninstall_summary = getattr(self.game_manager, "last_uninstall_summary", None)
            self.uninstall_complete.emit(success, str(err) if err else "")
        except Exception as e:
            self.uninstall_complete.emit(False, str(e))

    def _on_uninstall_complete(self, success: bool, error: str) -> None:
        """Slot to handle uninstall completion."""
        if self._uninstall_progress_dialog:
            self._uninstall_progress_dialog.close()
            self._uninstall_progress_dialog = None

        parent = self._dialog_parent()
        if success:
            summary = getattr(self, "_last_uninstall_summary", None)
            if not summary and hasattr(self, "game_manager"):
                summary = getattr(self.game_manager, "last_uninstall_summary", None)
            ThemedMessageBox.information(
                parent,
                "Uninstall Complete",
                summary or "Operation completed successfully."
            )
            if self._details_dialog:
                try:
                    self._details_dialog.accept()
                except RuntimeError as e:
                    logger.debug(f"[Library] Could not close the details dialog: {e}")
            self._refresh_game_list()
        else:
            ThemedMessageBox.critical(parent, "Error", f"Failed: {error}")

    def _wipe_sls_only(self, game_data: dict):
        """Delegate to the core de-integration seam.

        The implementation lives in ``core.deintegration`` so ``utils`` and
        ``managers`` can call it without importing this Qt mixin.
        The summary is stored on the instance (never the class) so two
        dialogs in one session can't leak each other's result.
        """
        from core import deintegration

        outcome = deintegration.wipe_sls_only(game_data)
        self.last_wipe_summary = outcome.summary
        return outcome.ok, outcome.error, outcome.summary

    def _fix_game_install(self, game_data: dict) -> None:
        path = game_data.get("library_path")
        appid = str(game_data.get("appid", ""))

        if not path or not appid or appid == "0":
            return

        acf = os.path.join(path, "steamapps", f"appmanifest_{appid}.acf")
        acf_existed = os.path.exists(acf)
        from utils.plugin_games import is_plugin_game
        is_at0m = (
            game_data.get("update_status") in ("at0m", "vapor", "at0-m")
            or is_plugin_game(appid)
        )

        # AT0-M mode with existing manifest: prompt user with options:
        # Top: Delete Manifest (.acf) [Recommended]
        # Bottom: Mark Update Only (StateFlags=6)
        if acf_existed and is_at0m:
            from ui.dialogs.atom_manifest_fix_dialog import (
                AtomManifestFixDialog,
                ACTION_DELETE_ACF,
                ACTION_MARK_UPDATE,
            )
            dlg = AtomManifestFixDialog(
                self,
                game_name=game_data.get("game_name", appid),
                appid=appid,
                acf_path=acf,
            )
            if not dlg.exec() or dlg.choice not in (ACTION_DELETE_ACF, ACTION_MARK_UPDATE):
                return

            if dlg.choice == ACTION_DELETE_ACF:
                try:
                    os.remove(acf)
                    logger.info(f"[Library] Deleted ACF manifest {acf} for {appid} (AT0-M mode)")
                    ThemedMessageBox.information(
                        self,
                        "Manifest Removed",
                        f"Deleted {os.path.basename(acf)}.\n\n"
                        "Please restart Steam now so Steam client can cleanly discover and adopt the installed files."
                    )
                    if hasattr(self, "game_manager") and self.game_manager:
                        try:
                            self.game_manager.scan_steam_libraries_async()
                        except Exception as e:
                            logger.debug(f"[Library] Steam library rescan request failed: {e}")
                except Exception as e:
                    logger.warning(f"Could not remove manifest file {acf}: {e}")
                    ThemedMessageBox.critical(self, "Error", f"Could not remove manifest file {acf}:\n{e}")
                return

            elif dlg.choice == ACTION_MARK_UPDATE:
                from utils.steam_acf import set_acf_state_flags
                ok = set_acf_state_flags(acf, 6)
                if ok:
                    logger.info(f"[Library] Set StateFlags=6 on ACF {acf} for {appid} (AT0-M mode)")
                    ThemedMessageBox.information(
                        self,
                        "Installation Set to Update",
                        f"Set state to update required (StateFlags=6) for {game_data.get('game_name', appid)}.\n\n"
                        "Steam will now show an update available to verify and adopt existing files. Please restart Steam."
                    )
                else:
                    logger.warning(f"Could not set StateFlags on manifest file {acf}")
                return
        # First try: repair the ACF in-place if it exists and is broken (ASSella mode)
        elif acf_existed:
            try:
                from utils.steam_acf import ensure_acf_has_installed_depots
                from utils.dlc_helpers import get_saved_depot_selection

                depot_ids = (
                    game_data.get("depot_ids")
                    or game_data.get("selected_depots_list")
                    or get_saved_depot_selection(appid)
                    or list((game_data.get("installed_depots") or {}).keys())
                    or []
                )
                status = ensure_acf_has_installed_depots(
                    acf, appid, depot_ids, game_data
                )
                if status == "written":
                    logger.info(f"[Library] In-place ACF repair succeeded for {appid}")
                    ThemedMessageBox.information(
                        self, "Done",
                        f"Installation repaired for {game_data.get('game_name', appid)}. "
                        "Steam should now recognize it as fully installed."
                    )
                    if hasattr(self, "game_manager") and self.game_manager:
                        try:
                            self.game_manager.scan_steam_libraries_async()
                        except Exception as e:
                            logger.debug(f"[Library] Steam library rescan request failed: {e}")
                    return
                elif status == "skipped":
                    # ACF is already valid — nothing to do
                    ThemedMessageBox.information(
                        self, "Done",
                        f"{game_data.get('game_name', appid)} ACF looks healthy — nothing to fix."
                    )
                    return
            except Exception as e:
                logger.warning(f"[Library] In-place ACF repair failed for {appid}: {e}")

            # If in-place repair didn't work, ask user before deleting
            if not self._confirm_action(
                "Confirm", "Remove manifest file? Steam will re-verify files."
            ):
                return
            try:
                os.remove(acf)
            except Exception as e:
                logger.warning(f"Could not remove manifest file {acf}: {e}")
        else:
            if not self._confirm_action(
                "Confirm", "Manifest file is missing. Repair installation and register with Steam?"
            ):
                return

        # Trigger SLSsteam install pipe and registration
        if sys.platform == "linux":
            try:
                from utils.slssteam_integration import install_via_sls, _experimental_mode_enabled, patch_acf_via_sls
                if is_at0m:
                    try:
                        from core.native_steam.native_steam_handoff import sync_manifests_to_depotcache
                        sync_manifests_to_depotcache(appid, path)
                    except Exception as s_err:
                        logger.debug(f"Depotcache sync during fix for {appid}: {s_err}")
                    install_via_sls(
                        appid=appid,
                        game_name=game_data.get("game_name", ""),
                        library_path=path,
                        game_data=game_data,
                    )
                elif _experimental_mode_enabled():
                    install_via_sls(
                        appid=appid,
                        game_name=game_data.get("game_name", ""),
                        library_path=path,
                        game_data=game_data,
                    )
                else:
                    patch_acf_via_sls(appid, library_path=path)
            except Exception as sls_err:
                logger.warning(f"SLS install error during fix for {appid}: {sls_err}")

        # Fallback: regenerate ACF if manifest still missing after failed repair (only for non-AT0-M games)
        if not is_at0m and not os.path.exists(acf):
            try:
                from utils.steam_manifest import write_acf_file
                info = None
                try:
                    from utils.kuroko.categories import Category, is_category_masked

                    if not is_category_masked(
                        Category.LIVE_API,
                        settings=getattr(self, "settings", None),
                    ):
                        from core.steam_api import get_depot_info_from_api
                        info = get_depot_info_from_api(appid)
                except Exception as e:
                    logger.debug(f"[Library] Could not look up depot info for {appid}: {e}")
                target_info = info or game_data
                write_acf_file(
                    path,
                    target_info,
                    size_on_disk=game_data.get("size_on_disk", 0),
                    include_depots=True,
                    logger=logger,
                )
                logger.info(f"Fallback ACF generated during fix for {appid}")
            except Exception as acf_err:
                logger.warning(f"Fallback ACF generation failed during fix for {appid}: {acf_err}")

        ThemedMessageBox.information(
            self,
            "Done",
            "Installation repaired. Steam will verify game files."
            if not acf_existed
            else "Manifest removed. Steam will re-verify files.",
        )

        if hasattr(self, "game_manager") and self.game_manager:
            try:
                self.game_manager.scan_steam_libraries_async()
            except Exception as e:
                logger.debug(f"[Library] Steam library rescan request failed: {e}")

    @staticmethod
    def _is_goldberg_applied(game_dir: str) -> bool:
        """Check for Goldberg backup files (.valve)."""
        from core.deintegration import is_goldberg_applied

        return is_goldberg_applied(game_dir)

    # ─────────────────────────────────────────────────────────────────────────
    # 4. Depot Selection & Configuration
    # ─────────────────────────────────────────────────────────────────────────

    def _update_depot_status_label(self, appid: str) -> None:
        if not hasattr(self, "depot_status_lbl") or not self.depot_status_lbl:
            return
        selection = load_depot_selection(appid, self.settings)
        if selection.selected:
            try:
                selected = selection.selected
                descriptions = selection.descriptions

                depot_names = []
                for d_id in selected:
                    desc = descriptions.get(d_id, "")
                    if not desc and morrenus_api:
                        fpath = morrenus_api.get_manifest_zip_path(appid, morrenus_api.get_selected_branch(appid))
                        if fpath.exists():
                            try:
                                from core.tasks.process_zip_task import ProcessZipTask
                                zip_task = ProcessZipTask()
                                parsed_data = zip_task.run(str(fpath))
                                desc = parsed_data.get("depots", {}).get(d_id, {}).get("desc", "")
                            except Exception as e:
                                logger.debug(f"[Library] Could not read the manifest description for depot {d_id}: {e}")

                    if desc:
                        desc_clean = re.sub(r"\s*-\s*Depot\s*" + re.escape(d_id), "", desc, flags=re.IGNORECASE).strip()
                        depot_names.append(f"{d_id} ({desc_clean})")
                    else:
                        depot_names.append(d_id)

                names_str = ", ".join(depot_names)
                self.depot_status_lbl.setText(f"Status: {len(selected)} depot(s) manually chosen:\n{names_str}")
            except Exception:
                self.depot_status_lbl.setText("Status: Error reading saved selection.")
        else:
            self.depot_status_lbl.setText("Status: Default (automatic download of all depots).")

    def _reset_depot_selection(self, game_data: dict) -> None:
        appid = str(game_data.get("appid", ""))
        if not appid or appid in ("0", "N/A", "unknown"):
            return
        
        clear_depot_selection(appid, self.settings)
        self._update_depot_status_label(appid)
        ThemedMessageBox.information(self, "Reset Successful", "Depot selection has been reset to default.")

    def _configure_depots(self, game_data: dict) -> None:
        appid = str(game_data.get("appid", "0"))
        if appid in ("0", "N/A", "unknown"):
            ThemedMessageBox.warning(self, "Error", "Invalid App ID.")
            return

        if not morrenus_api:
            ThemedMessageBox.critical(self, "Error", "API module missing.")
            return

        name = game_data.get("game_name", "Unknown")
        branch = morrenus_api.get_selected_branch(appid)
        fpath = morrenus_api.get_manifest_zip_path(appid, branch)

        if fpath.exists():
            self._show_depot_selection_dialog(str(fpath), game_data)
        else:
            from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
            self._download_progress_dialog = ThemedProgressDialog(
                f"Downloading manifest for {name}...", "Cancel", 0, 0, self
            )
            self._download_progress_dialog.show()

            self._configure_depots_after_download = game_data
            self.executor.submit(self._download_manifest_async, appid, game_data, branch)

    def _show_depot_selection_dialog(self, filepath: str, game_data: dict) -> None:
        from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
        from utils.main_thread import post_to_main_thread
        name = game_data.get("game_name", "Game")
        progress = ThemedProgressDialog(f"Loading depots for {name}...", None, 0, 0, self._dialog_parent())
        progress.show()

        _parse_metadata = (
            {"_require_proxy": True} if game_data.get("_require_proxy") else None
        )

        def _parse_worker():
            try:
                from core.tasks.process_zip_task import ProcessZipTask
                zip_task = ProcessZipTask()
                if _parse_metadata is not None:
                    return zip_task.run(filepath, _parse_metadata)
                return zip_task.run(filepath)
            except Exception as e:
                logger.error(f"[Library] Error parsing zip {filepath}: {e}", exc_info=True)
                return None

        def _on_parse_done(future):
            try:
                parsed_data = future.result()
            except Exception as e:
                logger.error(f"[Library] Worker failed parsing zip: {e}", exc_info=True)
                parsed_data = None
            post_to_main_thread(self._open_depot_dialog_after_parse, parsed_data, game_data, progress)

        future = self.executor.submit(_parse_worker)
        future.add_done_callback(_on_parse_done)

    def _open_depot_dialog_after_parse(self, parsed_data: dict, game_data: dict, progress=None) -> None:
        try:
            if progress:
                progress.close()
        except Exception as _silent_err:
            logger.debug("[actions] _open_depot_dialog_after_parse: ignored %s", _silent_err, exc_info=False)

        if not parsed_data or not parsed_data.get("depots"):
            ThemedMessageBox.warning(self, "No Depots Found", "Could not parse depots for this game.")
            return

        try:
            if parsed_data and parsed_data.get("depots"):
                from ui.dialogs.depotselection import DepotSelectionDialog
                from ui.dialogs.depot_selection.operations import DepotOperation
                depots = parsed_data.get("depots")
                appid = str(parsed_data["appid"])
                
                selected_depots = list(
                    load_depot_selection(appid, self.settings).selected
                ) or None

                _dialog_targets = _job_manifest_targets(parsed_data, game_data)
                depot_dialog = DepotSelectionDialog(
                    parsed_data["appid"],
                    parsed_data.get("game_name", ""),
                    depots,
                    parsed_data.get("header_url"),
                    self._dialog_parent(),
                    branch=_dialog_targets["branch"],
                    require_proxy=bool(
                        parsed_data.get("_require_proxy") or game_data.get("_require_proxy")
                    ),
                    manifest_targets=_dialog_targets,
                    branches=parsed_data.get("branches") or game_data.get("branches"),
                    selected_depots=selected_depots,
                    is_single_depot=(len(depots) == 1),
                    missing_hubcap_depots=parsed_data.get("missing_depots_from_hubcap"),
                    missing_depots_info=parsed_data.get("missing_depots_info"),
                    refetched_depots=game_data.get("_recovered_depot_ids") or parsed_data.get("refetched_depots"),
                    current_build_id=str(_dialog_targets.get("build_id") or ("" if _dialog_targets.get("require_proxy") else (parsed_data.get("buildid") or game_data.get("buildid") or ""))).strip(),
                    library_path=game_data.get("library_path") or game_data.get("install_path"),
                    show_storage=True,
                    lock_storage=True,
                    editions=parsed_data.get("editions") or game_data.get("editions"),
                    # Tools > Configure only saves a selection; it downloads nothing.
                    operation=DepotOperation.CONFIGURE,
                )
                if depot_dialog.exec():
                    chosen = depot_dialog.get_selected_depots()
                    if chosen:
                        try:
                            from managers.db_manager import DatabaseManager
                            db = DatabaseManager()
                            for c_did in chosen:
                                db.clear_missing_hubcap_depot(appid, str(c_did))
                        except Exception as e:
                            logger.debug(f"[Library] Could not clear recovered-depot records for {appid}: {e}")
                        all_depots_dict = depot_dialog.depots if hasattr(depot_dialog, "depots") else depots
                        save_depot_selection(appid, chosen, all_depots_dict, self.settings)
                        # If game is in AT0-M mode, keep SLSsteam AdditionalDepots in sync
                        if game_data and (game_data.get("is_atom") or game_data.get("is_vapor") or game_data.get("is_plugin_game")):
                            try:
                                from utils.plugin_games import register_plugin_game, load_plugin_library
                                lib = load_plugin_library()
                                rec = lib.get(appid, {})
                                d_names = {d_id: depots.get(d_id, {}).get("desc", "") for d_id in chosen}
                                dlc_appids = rec.get("dlc_appids", [])
                                if not dlc_appids:
                                    from utils.dlc_helpers import get_all_dlcs_for_app
                                    discovered_dlcs = get_all_dlcs_for_app(appid, game_data, allow_network=False)
                                    dlc_appids = [str(d["dlc_appid"]) for d in discovered_dlcs if d.get("dlc_appid")]
                                register_plugin_game(
                                    appid=appid,
                                    name=game_data.get("game_name", ""),
                                    depot_ids=chosen,
                                    decryption_keys=rec.get("keys", {}),
                                    installdir=game_data.get("install_dir", ""),
                                    depot_names=d_names,
                                    dlc_appids=dlc_appids,
                                    is_dlc_only=bool(rec.get("dlc_only", False)),
                                    app_token=rec.get("token") or (game_data.get("app_token") or game_data.get("token") if game_data else None),
                                )
                            except Exception as _e:
                                logger.warning(f"Could not sync AT0-M depots after selection: {_e}")

                        self._update_depot_status_label(appid)
                        ThemedMessageBox.information(self, "Success", "Depot selection saved successfully.")
                    else:
                        ThemedMessageBox.warning(self, "Warning", "No depots selected. Depot selection not saved.")
        except Exception as e:
            logger.error(f"Failed to show depot selection dialog: {e}", exc_info=True)
            ThemedMessageBox.critical(self, "Error", f"Failed to load depots: {e}")

    # ─────────────────────────────────────────────────────────────────────────
    # 5. Manifest Fetch, Smart Update & Job Submissions
    # ─────────────────────────────────────────────────────────────────────────

    def _check_goldberg_async(self, path: str) -> None:
        """Background task to check Goldberg status."""
        is_applied = LibraryActionsMixin._is_goldberg_applied(path)
        self.goldberg_check_complete.emit(is_applied)

    def _on_goldberg_check_complete(self, is_applied: bool) -> None:
        """Slot to update UI after background check."""
        if not hasattr(self, "gb_btn"):
            return

        self.gb_btn.setText("Remove Goldberg" if is_applied else "Apply Goldberg")
        self.gb_btn.setEnabled(True)

        if is_applied:
            self.gb_btn.setStyleSheet(
                f"border: 1px solid {self.accent_color}; color: {self.accent_color};"
            )
        else:
            self.gb_btn.setStyleSheet("")

    def _fetch_game_manifest(
        self, game_data: dict, dialog: QDialog = None, download_only: bool = False,
        local_path_override: str = None, branch: str = None, is_verify: bool = False
    ) -> None:
        """Trigger background manifest download and show progress."""
        logger.debug(f"_fetch_game_manifest entry: appid={(game_data or {}).get('appid')} branch={branch} is_verify={is_verify}")
        def _reset_btn():
            target_dlg = dialog or getattr(self, "_details_dialog", None)
            if target_dlg and hasattr(target_dlg, "validate_btn"):
                try:
                    target_dlg.validate_btn.set_loading(False)
                    target_dlg.validate_btn.setEnabled(True)
                    from ui.dialogs.game_details.info_tab import update_validate_button
                    update_validate_button(target_dlg)
                except Exception as _e:
                    logger.debug(f"Could not reset dialog button: {_e}")

        if not morrenus_api:
            _reset_btn()
            ThemedMessageBox.critical(self, "Error", "API module missing.")
            return

        app_id = str(game_data.get("appid"))
        if app_id in ("0", "N/A", "unknown"):
            _reset_btn()
            ThemedMessageBox.critical(self, "Error", f"Invalid AppID: {app_id}")
            return

        if not hasattr(self, "_active_fetches"):
            self._active_fetches = set()
        if app_id in self._active_fetches:
            _reset_btn()
            logger.warning(f"Fetch/update already in progress for AppID {app_id}, ignoring duplicate request.")
            return
        self._active_fetches.add(app_id)

        # Immutable job policy snapshot for this update entry, taken ONCE
        # here — before branch selection, the Voices prompt, and the
        # recovered-depots preflight below (which must go local-only when
        # required). An existing True in game_data is never weakened.
        from utils.kuroko.categories import cdn_requires_route

        job_require_proxy = bool(game_data.get("_require_proxy")) or cdn_requires_route(
            settings=getattr(self, "settings", None)
        )

        name = game_data.get("game_name", "Unknown")
        status = game_data.get("update_status")

        if not branch:
            branch = morrenus_api.get_selected_branch(app_id)
        logger.info(f"Fetching manifest for {name} ({app_id}) on branch '{branch}'")

        game_data = dict(game_data)
        game_data["branch"] = branch
        if job_require_proxy:
            # Carry policy, never a tunnel URL, through Verify and queued repairs.
            game_data["_require_proxy"] = True
        if is_verify:
            from utils.kuroko.categories import Category, is_category_masked

            game_data["_verify_local_only"] = is_category_masked(
                Category.LIVE_API, settings=getattr(self, "settings", None)
            )
            game_data["_is_verify"] = True
            game_data["_operation"] = "verify"
        else:
            game_data["_operation"] = "download"
        self.settings.setValue(f"selected_branch/{app_id}", branch)

        is_pinned = bool(
            self.settings.value(f"pin_build/{app_id}", False, type=bool)
            or game_data.get("_pin_build")
            or game_data.get("pin_build")
        )
        is_rollback = (
            local_path_override is not None
            or is_pinned
            or bool(game_data.get("_is_rollback"))
        )
        if is_pinned and is_verify:
            if download_only:
                # Refetch (download_only) keeps the pre-existing refusal
                # verbatim; only a real verify routes to the pinned session.
                self._active_fetches.discard(app_id)
                _reset_btn()
                ThemedMessageBox.warning(
                    self, "Pinned Verify Unavailable",
                    "The pinned build cannot yet be verified safely: its snapshot and installed build identity cannot be confirmed. Unpin only if you intend to verify the latest branch instead."
                )
                return
            # Pinned verify: offline against the pinned snapshot bundle,
            # identity-confirmed inside the session resolver. Never falls
            # through to the classic local/live path below.
            pinned_bid = ""
            for _cand in (game_data.get("pinned_build_id"), game_data.get("buildid")):
                _v = str(_cand or "").strip()
                if _v and _v != "0":
                    pinned_bid = _v
                    break
            if not pinned_bid:
                _v = str(
                    self.settings.value(f"pinned_build_id/{app_id}", "", type=str) or ""
                ).strip()
                if _v and _v != "0":
                    pinned_bid = _v
            if not pinned_bid:
                try:
                    from utils.build_identity import read_installed_build

                    _v = str(read_installed_build(app_id) or "").strip()
                except Exception as _bid_err:
                    logger.debug(
                        f"[LibraryActions] Pinned build-id lookup failed for {app_id}: {_bid_err}"
                    )
                    _v = ""
                if _v and _v != "0":
                    pinned_bid = _v
            snapshot_zip = None
            if local_path_override and Path(local_path_override).is_file():
                snapshot_zip = str(local_path_override)
            elif pinned_bid:
                snapshot_zip = str(
                    Path(get_base_path())
                    / "hubcap_manifests"
                    / f"accela_fetch_{app_id}_build_{pinned_bid}.zip"
                )
            self._start_pinned_verify_session(
                app_id, branch, name, game_data, dialog, pinned_bid, snapshot_zip
            )
            return
        if is_pinned:
            game_data["_pin_build"] = True
            game_data["_is_rollback"] = True

        # Curated / Recommended Builds Check ("Voices")
        if not download_only and not is_rollback:
            try:
                from managers.voices_manager import VoicesManager
                vm = VoicesManager.get_instance()
                rec = vm.get_recommendation(app_id, name)
                if rec and rec.get("recommended_build_id"):
                    rec_bid = str(rec["recommended_build_id"]).strip()
                    current_bid = str(game_data.get("buildid") or "").strip()
                    is_pinned = self.settings.value(f"pin_build/{app_id}", False, type=bool)
                    if not is_pinned or (current_bid and current_bid != rec_bid):
                        from ui.dialogs.recommended_build_dialog import (
                            RecommendedBuildPromptDialog,
                            ACTION_RECOMMENDED,
                            ACTION_LATEST,
                            ACTION_BROWSE,
                        )
                        accent = getattr(self, "accent_color", "#4c8df5")
                        prompt = RecommendedBuildPromptDialog(
                            parent=self._dialog_parent(),
                            app_id=str(app_id),
                            game_name=name,
                            recommended_build_id=rec_bid,
                            current_build_id=current_bid,
                            reason=rec.get("reason", ""),
                            accent_color=accent,
                        )
                        prompt.exec()
                        action = prompt.get_action()
                        if action == ACTION_RECOMMENDED:
                            game_data["_pin_build"] = True
                            game_data["_recommended_build_id"] = rec_bid
                            game_data["_rec_depots"] = rec.get("depots", [])
                            game_data["_rec_overrides"] = rec.get("manifest_overrides", {})
                            logger.info(f"[LibraryActions] User chose recommended build {rec_bid} for {name} ({app_id})")
                        elif action == ACTION_BROWSE:
                            if job_require_proxy:
                                # Build browsing launches unrouted network
                                # lookups: refuse unsupported under a
                                # required route (full rewrite out of scope).
                                ThemedMessageBox.warning(
                                    self,
                                    "Browse Builds Unavailable",
                                    "Browsing historical builds requires "
                                    "unrouted network lookups, which are "
                                    "unavailable under this job's required "
                                    "Stealth route. Choose the recommended "
                                    "or latest build instead.",
                                )
                                if hasattr(self, "_active_fetches"):
                                    self._active_fetches.discard(app_id)
                                _reset_btn()
                                return
                            from ui.dialogs.build_selection_dialog import BuildSelectionDialog
                            dlg = BuildSelectionDialog(
                                parent=self._dialog_parent(),
                                app_id=str(app_id),
                                game_name=name,
                                current_build_id=current_bid,
                                accent_color=accent,
                            )
                            if dlg.exec():
                                chosen_bid, patch_depots = dlg.get_selected_build()
                                if chosen_bid:
                                    game_data["_pin_build"] = True
                                    game_data["_recommended_build_id"] = chosen_bid
                                    game_data["_rec_depots"] = []
                                    game_data["_rec_overrides"] = patch_depots
                            else:
                                if hasattr(self, "_active_fetches"):
                                    self._active_fetches.discard(app_id)
                                _reset_btn()
                                return
                        elif action == ACTION_LATEST:
                            logger.info(f"[LibraryActions] User chose latest manifest build for {name} ({app_id})")
                        else:
                            if hasattr(self, "_active_fetches"):
                                self._active_fetches.discard(app_id)
                            _reset_btn()
                            return
            except Exception as _rec_err:
                logger.warning(f"[LibraryActions] Error checking voices recommendation: {_rec_err}")

        # Local zip path (for Verify or Rollback)
        fpath = morrenus_api.get_manifest_zip_path(app_id, branch)
        is_fresh = self._is_manifest_fresh(app_id, branch)

        # Verify resolves only installed targets on its worker. Do not probe optional
        # depot providers on the GUI thread before an offline or live audit.
        has_recovered_missing = False
        # Smart Update discovers depots on its worker; don't block Qt probing the provider first.
        smart_update = status == "update_available" and (not is_fresh or not fpath.exists())
        if not is_verify and not is_rollback and not download_only and not smart_update:
            try:
                from managers.db_manager import DatabaseManager
                db_missing = DatabaseManager().get_missing_hubcap_depots(app_id)
                if db_missing:
                    if job_require_proxy:
                        # Required route: local cache only. The key index
                        # supports allow_network=False; manifest contents
                        # has no local-only interface, so that remote lookup
                        # is skipped entirely (a cold cache simply reports
                        # nothing recovered on this pass).
                        hubcap_keys = morrenus_api.get_hubcap_depot_keys(allow_network=False)
                        existing_keys = hubcap_keys.get("existing_depot_ids", set()) if isinstance(hubcap_keys, dict) else set()
                        hubcap_manifests = set()
                    else:
                        hubcap_keys = morrenus_api.get_hubcap_depot_keys(allow_network=True)
                        existing_keys = hubcap_keys.get("existing_depot_ids", set()) if isinstance(hubcap_keys, dict) else set()
                        contents_data = morrenus_api.get_manifest_contents(app_id, branch=branch)
                        hubcap_manifests = contents_data.get("depot_ids", set()) if isinstance(contents_data, dict) else set()

                    recovered_dids = []
                    for entry in db_missing:
                        m_did = str(entry["depot_id"])
                        if m_did in existing_keys or m_did in hubcap_manifests:
                            recovered_dids.append(m_did)

                    if recovered_dids:
                        logger.info(
                            f"[DepotDiscovery] Hubcap has recovered {len(recovered_dids)} previously missing depot(s) "
                            f"for App {app_id}: {recovered_dids}. Forcing fresh manifest download."
                        )
                        has_recovered_missing = True
                        game_data["_recovered_depot_ids"] = recovered_dids
            except Exception as _disc_err:
                logger.debug(f"[DepotDiscovery] Error checking recovered depots for {app_id}: {_disc_err}")

        # Check if local build is older than remote branch build
        branch_bid = str(self.settings.value(f"last_checked_branch_buildid/{app_id}", "")).strip()
        local_bid = str(game_data.get("buildid") or "").strip()
        bid_outdated = False
        if branch_bid and local_bid and branch_bid not in ("", "0") and local_bid not in ("", "0", "Unknown"):
            try:
                bid_outdated = int(branch_bid) > int(local_bid)
            except (ValueError, TypeError):
                bid_outdated = False

        # Authoritative verify resolution (unpinned verify only): live PICS
        # tiers decide between local reuse, free provider refresh, or a
        # quota-costing provider fetch. Pinned/rollback keeps the strict local
        # path below; Refetch (download_only) keeps the classic download path.
        if is_verify and not download_only and not is_rollback:
            self._start_verify_session(app_id, branch, name, game_data, dialog, fpath)
            return

        local_path = None
        if is_rollback and local_path_override and Path(local_path_override).exists():
            local_path = local_path_override
        elif (
            fpath.exists()
            and not has_recovered_missing
            and (is_verify or (not bid_outdated and (status != "update_available" or is_fresh)))
        ):
            local_path = str(fpath)

        if local_path and not download_only:
            logger.info(f"Using local manifest zip for verify/rollback: {local_path}")
            if hasattr(self, "_active_fetches"):
                self._active_fetches.discard(app_id)
            self._submit_job(local_path, game_data, dialog)
            return

        # Smart Update Mode routing. This is the normal update path: live PICS
        # GIDs + cached keys, with the bundle provider consulted only when a
        # key is actually missing. No silent classic fallback: a provider error
        # must be shown, not replaced with a possibly stale full zip.
        if not is_rollback and not download_only and status == "update_available":
            logger.info(f"[Smart Update] Routing {name} ({app_id}) branch '{branch}' through SmartUpdateTask")
            self._handle_smart_update(
                app_id, name, game_data, dialog, branch=branch,
                require_proxy=job_require_proxy,
            )
            return

        if not local_path:
            if download_only:
                game_data = game_data.copy()
                game_data["_download_only"] = True
            self._handle_download_manifest(app_id, name, game_data, dialog, branch=branch)
        else:
            if not download_only:
                if is_rollback:
                    game_data = game_data.copy()
                    game_data["_is_rollback"] = True
                self._submit_job(local_path, game_data, dialog)

    def _start_verify_session(self, app_id: str, branch: str, name: str,
                              game_data: dict, dialog, fpath) -> None:
        """Hand one Verify continuation to core.verify_flow.VerifySession.

        The session resolves live PICS, owns the offline/refresh/key-bundle
        choices, and calls back into this dialog only to render a prompt or
        submit the result. No continuation state is kept in the mixin.
        """
        verified_dir = _resolve_verify_install_dir(self, app_id, game_data)
        if not verified_dir:
            self._dismiss_steam_loading_overlay()
            ThemedMessageBox.warning(
                self,
                "Verify Failed",
                "Cannot confirm the installed game directory for this verify. "
                "Rescan the game library and try again.",
            )
            self._cancel_verify_fetch(app_id, dialog)
            return
        if not game_data.get("install_path") or not os.path.isdir(str(game_data.get("install_path"))):
            game_data = dict(game_data)
            game_data["install_path"] = verified_dir

        from core.verify_flow import VerifySession, run_readonly_verify_audit

        host = _LibraryVerifyHost(self, app_id, branch, name, dialog)

        def _audit(*args, **kwargs):
            # Wrapper keeps VerifySession's auditor contract unchanged while
            # routing live progress into the host's progress dialog.
            post_to_main_thread(host.begin_progress)
            return run_readonly_verify_audit(
                *args, on_progress=host.on_progress, **kwargs
            )

        # Unconditional: the audit is read-only and returns None when
        # unavailable (no binary/state), falling through to normal submit.
        session = VerifySession(
            app_id, branch, name, game_data, fpath, host=host,
            auditor=_audit,
        )
        host.attach_session(session)
        session.start()

    def _start_pinned_verify_session(
        self, app_id: str, branch: str, name: str,
        game_data: dict, dialog, pinned_bid: str, snapshot_zip,
    ) -> None:
        """Pinned Verify against the pinned snapshot bundle (offline, fail-closed).

        Installed identity is confirmed against the snapshot inside the
        session resolver (ACF/jobspec GIDs + build ids) and the read-only
        audit must produce a result; any doubt refuses the verify with an
        explicit warning instead of falling through to live manifests.
        """
        def _fail(detail: str) -> None:
            self._dismiss_steam_loading_overlay()
            ThemedMessageBox.warning(self, "Pinned Verify Unavailable", detail)
            self._cancel_verify_fetch(app_id, dialog)

        verified_dir = _resolve_verify_install_dir(self, app_id, game_data)
        if not verified_dir:
            _fail(
                "Cannot confirm the installed game directory for this pinned verify. "
                "Rescan the game library and try again."
            )
            return
        if not pinned_bid or not snapshot_zip or not Path(snapshot_zip).is_file():
            _fail(
                "The pinned build cannot be verified safely: its snapshot bundle "
                "cannot be located. Refusing to verify the pinned build against "
                "live manifests."
            )
            return
        if not game_data.get("install_path") or not os.path.isdir(str(game_data.get("install_path"))):
            game_data = dict(game_data)
            game_data["install_path"] = verified_dir

        from core.verify_flow import (
            VerifySession,
            resolve_pinned_verify_outcome,
            run_readonly_verify_audit,
        )

        host = _LibraryVerifyHost(self, app_id, branch, name, dialog)
        snapshot_zip_str = str(snapshot_zip)
        resolved_install = str(game_data.get("install_path") or verified_dir)

        def _pinned_resolver(*_args, **_kwargs):
            return resolve_pinned_verify_outcome(
                app_id, pinned_bid, snapshot_zip_str, resolved_install
            )

        def _audit(*args, **kwargs):
            post_to_main_thread(host.begin_progress)
            return run_readonly_verify_audit(
                *args, on_progress=host.on_progress, **kwargs
            )

        session = VerifySession(
            app_id, branch, name, game_data, snapshot_zip_str, host=host,
            resolver=_pinned_resolver,
            auditor=_audit,
        )
        host.attach_session(session)
        session.start()

    def _cancel_verify_fetch(self, app_id: str, dialog) -> None:
        """Discard an in-flight verify fetch and restore the Verify button."""
        if hasattr(self, "_active_fetches"):
            self._active_fetches.discard(str(app_id))
        try:
            if dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn:
                dialog.validate_btn.set_loading(False)
                dialog.validate_btn.setEnabled(True)
                dialog._validate_click_pending = False
                dialog.validate_btn.setToolTip("")
                dialog._update_validate_button()
        except Exception as e:
            logger.debug(f"[Library] Could not reset the validate button: {e}")

    def _handle_smart_update(
        self, app_id: str, name: str, game_data: dict, dialog, branch: str = None,
        allow_key_repair: bool = True, require_proxy: bool = None,
    ) -> None:
        """Assemble a live manifest plan from cached keys + PICS, then submit it.

        Smart Update is provider-neutral: Wudrm/ManifestDeX generate the live
        manifests, while the selected bundle provider is only asked for keys
        that are actually missing. A provider failure is reported, never
        silently replaced with a stale full zip.
        """
        from core.tasks.smart_update_task import SmartUpdateTask
        from utils.main_thread import post_to_main_thread

        app_id = str(app_id)
        # Immutable job policy: snapshot the Stealth setting ONCE at
        # dispatch. needs_keys, key repair, and the retry all carry this
        # same bool — a later settings flip must never weaken the route
        # mid-job (reading a bool setting here is local, no network).
        if require_proxy is None:
            _settings = getattr(self, "settings", None)
            if _settings is not None:
                from utils.kuroko.categories import cdn_requires_route

                require_proxy = cdn_requires_route(settings=_settings)
        branch = branch or game_data.get("branch") or morrenus_api.get_selected_branch(app_id)
        if not hasattr(self, "_smart_runners"):
            self._smart_runners = {}
        if not hasattr(self, "_smart_key_retry_apps"):
            self._smart_key_retry_apps = set()

        task = SmartUpdateTask(app_id, name, branch=branch, require_proxy=require_proxy,
                               install_path=game_data.get("install_path"))
        self._smart_runners[app_id] = task

        terminal_seen = threading.Event()

        def _drop_runner():
            if getattr(self, "_smart_runners", {}).get(app_id) is task:
                self._smart_runners.pop(app_id, None)

        def _on_progress(msg: str) -> None:
            logger.info(f"[Smart Update] {msg}")
            overlay = getattr(self, "_steam_tab_loading_overlay", None)
            if overlay:
                try:
                    overlay.set_label(msg)
                except Exception:
                    pass

        def _on_finished(assembled: dict) -> None:
            _drop_runner()
            self._smart_key_retry_apps.discard(app_id)
            if not assembled:
                self._smart_update_failed(
                    name, dialog, "Smart Update returned no assembled data.",
                    app_id=app_id,
                )
                return
            if hasattr(self, "_active_fetches"):
                self._active_fetches.discard(app_id)
            local_path = assembled.get("zip_path") or str(
                morrenus_api.get_manifest_zip_path(app_id, branch)
            )
            self._mark_manifest_fresh(app_id, branch)
            try:
                merged = dict(game_data)
                merged.update(assembled)
                self._submit_job(local_path, merged, dialog)
            except RuntimeError as e:
                logger.debug(f"[Smart Update] Could not submit assembled job: {e}")
                self._smart_update_failed(name, dialog, str(e), app_id=app_id)

        def _on_needs_keys(depot_ids: object) -> None:
            _drop_runner()
            ids = [str(d) for d in (depot_ids or []) if str(d).strip()]
            if not allow_key_repair or app_id in self._smart_key_retry_apps:
                self._smart_keys_unavailable(name, dialog, ids, app_id=app_id)
                return
            self._smart_key_retry_apps.add(app_id)
            self._repair_smart_keys(
                app_id, name, game_data, dialog, branch, ids,
                require_proxy=require_proxy,
            )

        def _on_provider_error(message: str) -> None:
            _drop_runner()
            self._smart_key_retry_apps.discard(app_id)
            self._smart_update_failed(name, dialog, str(message), app_id=app_id)

        def _on_pics_error(message: str) -> None:
            _drop_runner()
            self._smart_key_retry_apps.discard(app_id)
            self._smart_update_failed(
                name, dialog,
                f"Could not read the live Steam build for this game.\n\n{message}",
                app_id=app_id,
            )

        def _on_crash(message: str) -> None:
            _drop_runner()
            self._smart_key_retry_apps.discard(app_id)
            self._smart_update_failed(name, dialog, message, app_id=app_id)

        # SmartUpdateTask does live PICS + manifest generation. Run it in the
        # executor, but keep every signal callback on the GUI thread: these
        # receivers touch the button, overlay and dialogs.
        def _post_progress(msg: str) -> None:
            post_to_main_thread(_on_progress, msg)

        def _post_finished(assembled: dict) -> None:
            terminal_seen.set()
            post_to_main_thread(_on_finished, assembled)

        def _post_needs_keys(depot_ids: object) -> None:
            terminal_seen.set()
            post_to_main_thread(_on_needs_keys, depot_ids)

        def _post_provider_error(message: str) -> None:
            terminal_seen.set()
            post_to_main_thread(_on_provider_error, message)

        def _post_pics_error(message: str) -> None:
            terminal_seen.set()
            post_to_main_thread(_on_pics_error, message)

        def _post_error(message: str) -> None:
            # Unexpected task failure (incl. no stealth route): reuse the
            # crash handler; terminal_seen suppresses the _run_task wrapper's
            # duplicate crash post for the same failure.
            terminal_seen.set()
            post_to_main_thread(_on_crash, message)

        task.progress.connect(_post_progress)
        task.finished.connect(_post_finished)
        task.needs_keys.connect(_post_needs_keys)
        task.provider_error.connect(_post_provider_error)
        task.pics_error.connect(_post_pics_error)
        task.error.connect(_post_error)

        def _run_task() -> None:
            try:
                task.run()
            except Exception as e:
                logger.error(
                    f"[Smart Update] Task crashed for AppID {app_id}: {e}",
                    exc_info=True,
                )
                if not terminal_seen.is_set():
                    post_to_main_thread(_on_crash, f"Smart Update crashed: {e}")

        try:
            self.executor.submit(_run_task)
        except Exception as e:
            logger.error(f"[Smart Update] Could not start task for AppID {app_id}: {e}")
            _on_crash(f"Smart Update could not start: {e}")

    def _repair_smart_keys(
        self, app_id: str, name: str, game_data: dict, dialog, branch: str,
        missing_ids: list, require_proxy: bool = None,
    ) -> None:
        """Fetch the selected provider bundle, import its keys, and retry once."""
        from utils.main_thread import post_to_main_thread
        from core.manifest_provider import get_active_provider_label

        provider_label = get_active_provider_label(full=True)
        if dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn:
            dialog.validate_btn.setText("Fetching depot keys...")
            dialog.validate_btn.setToolTip(
                f"Asking {provider_label} for the depot keys Smart Update needs."
            )
        overlay = getattr(self, "_steam_tab_loading_overlay", None)
        if overlay:
            overlay.set_label(f"Fetching depot keys from {provider_label}...")

        def _worker():
            from managers.depot_key_manager import DepotKeyManager
            from core.verify_flow import _has_usable_key

            fpath, error = None, ""
            refreshed = set()
            proxy_mgr = None
            _release = None
            try:
                # Acquire on this worker thread (never the GUI thread above):
                # same owner/helper SmartUpdateTask uses, snapshot once.
                from core.tasks.smart_update_task import (
                    acquire_preparation_proxy,
                    release_preparation_proxy,
                )

                _release = release_preparation_proxy
                from utils.kuroko.redact import redact_proxy_text, redact_proxy_url

                try:
                    # NOTE: distinct target name — assigning to
                    # `require_proxy` here would make it worker-local and
                    # shadow the enclosing job snapshot on the RHS read.
                    proxy_url, proxy_mgr, acquired_require = acquire_preparation_proxy(
                        require_proxy
                    )
                except Exception as e:
                    # Fail closed (no implicit direct consent): the bundle
                    # fetch is not attempted at all without the route.
                    error = (
                        "Stealth proxy unavailable, so the provider key fetch "
                        f"was not attempted: {redact_proxy_text(e)}"
                    )
                    logger.error(
                        f"[Smart Update] Key repair proxy acquire failed for AppID {app_id}: {error}"
                    )
                else:
                    if proxy_url:
                        logger.info(
                            "[Smart Update] Key repair routing through stealth proxy "
                            f"({redact_proxy_url(proxy_url)}) for AppID {app_id}"
                        )
                    before = DepotKeyManager().get_depot_keys(app_id) or {}
                    fpath, error = morrenus_api.download_manifest(
                        app_id, branch=branch, force_update=True,
                        proxy_url=proxy_url, require_proxy=acquired_require,
                    )
                    if error:
                        error = redact_proxy_text(error, proxy_url=proxy_url)
                    if fpath and not error:
                        try:
                            from core.tasks.process_zip_task import ProcessZipTask
                            # Lease stays held until the parser completes
                            # (released in this worker's finally below).
                            ProcessZipTask().run(
                                fpath, proxy_url=proxy_url, require_proxy=acquired_require
                            )
                            after = DepotKeyManager().get_depot_keys(app_id) or {}
                            refreshed = {
                                str(did) for did, value in after.items()
                                if _has_usable_key(after, did)
                                and str(value).strip().lower() != str(before.get(did, "")).strip().lower()
                            }
                            if not refreshed:
                                error = "The provider returned no new usable depot keys."
                        except Exception as e:
                            logger.error(
                                f"[Smart Update] Could not import keys from {provider_label} bundle: "
                                f"{redact_proxy_text(e)}"
                            )
                            error = (
                                "The downloaded key bundle could not be parsed: "
                                f"{redact_proxy_text(e)}"
                            )
            except Exception as e:
                safe = redact_proxy_text(e) if "redact_proxy_text" in locals() else str(e)
                logger.error(
                    f"[Smart Update] Key fetch from {provider_label} failed for AppID {app_id}: {safe}"
                )
                error = f"The provider key fetch failed: {safe}"
            finally:
                if _release is not None:
                    _release(proxy_mgr)
            post_to_main_thread(_on_keys_ready, refreshed, error)

        def _on_keys_ready(refreshed: set, error: str) -> None:
            still_missing = [did for did in missing_ids if str(did) not in refreshed]
            if not refreshed or still_missing:
                missing_text = ", ".join(str(d) for d in still_missing)
                detail = f"\n\nMissing depot(s): {missing_text}" if still_missing else ""
                reason = error or (
                    f"{provider_label} did not return usable keys for this game."
                )
                logger.warning(
                    f"[Smart Update] Key repair via {provider_label} failed for AppID {app_id}: "
                    f"{reason}; missing={still_missing}"
                )
                self._smart_key_retry_apps.discard(app_id)
                self._smart_update_failed(
                    name, dialog,
                    f"ASSella asked {provider_label} for the depot keys Smart Update needs, "
                    f"but they were not available.\n\n{reason}{detail}\n\n"
                    "Try updating the provider or choose a different manifest provider in Settings.",
                    app_id=app_id,
                )
                return

            logger.info(
                f"[Smart Update] Key repair via {provider_label} succeeded for AppID {app_id}; retrying."
            )
            self._handle_smart_update(
                app_id, name, game_data, dialog, branch=branch, allow_key_repair=False,
                require_proxy=require_proxy,
            )

        self.executor.submit(_worker)

    def _reset_smart_button(self, dialog, app_id: str = "") -> None:
        # Drop the duplicate-request guard before recomputing the label:
        # update_validate_button() returns early while the app is still in
        # _active_fetches, leaving "Preparing Update..." on screen.
        if app_id and hasattr(self, "_active_fetches"):
            self._active_fetches.discard(str(app_id))
        try:
            if dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn:
                dialog.validate_btn.set_loading(False)
                dialog.validate_btn.setEnabled(True)
                dialog.validate_btn.setToolTip("")
            if dialog:
                from ui.dialogs.game_details.info_tab import update_validate_button
                update_validate_button(dialog)
        except Exception as e:
            logger.debug(f"[Smart Update] Could not reset the update button: {e}")

    def _smart_update_failed(self, name: str, dialog, message: str, app_id: str = "") -> None:
        self._reset_smart_button(dialog, app_id=app_id)
        self._dismiss_steam_loading_overlay()
        ThemedMessageBox.critical(
            self,
            "Update Failed",
            f"ASSella could not prepare the update for {name}.\n\n{message}",
        )

    def _smart_keys_unavailable(self, name: str, dialog, missing_ids: list, app_id: str = "") -> None:
        from core.manifest_provider import get_active_provider_label

        self._reset_smart_button(dialog, app_id=app_id)
        self._dismiss_steam_loading_overlay()
        provider_label = get_active_provider_label(full=True)
        missing_text = ", ".join(str(d) for d in missing_ids)
        detail = f"\n\nDepot(s): {missing_text}" if missing_ids else ""
        ThemedMessageBox.critical(
            self,
            "Depot Keys Missing",
            f"ASSella could not get the depot keys Smart Update needs for {name} "
            f"from {provider_label}.{detail}\n\n"
            "The update was not installed. Refresh the provider in Settings, or choose "
            "a different manifest provider and try again.",
        )

    def _mark_manifest_fresh(self, app_id: str, branch: str) -> None:
        """Remember that this bundle was fetched for this branch (and build)."""
        self.settings.setValue(f"manifest_is_fresh/{app_id}", True)
        self.settings.setValue(f"manifest_is_fresh_branch/{app_id}", branch or "public")
        latest_id = self.settings.value(f"latest_steam_manifest_id/{app_id}", "", type=str)
        if latest_id:
            self.settings.setValue(f"fetched_manifest_id/{app_id}", latest_id)

    def _is_manifest_fresh(self, app_id: str, branch: str) -> bool:
        """App-level freshness stamp, scoped to the branch it was fetched for."""
        if not self.settings.value(f"manifest_is_fresh/{app_id}", False, type=bool):
            return False
        stamped_branch = self.settings.value(f"manifest_is_fresh_branch/{app_id}", "", type=str)
        return not stamped_branch or stamped_branch == (branch or "public")

    def _handle_download_manifest(self, app_id, name, game_data, dialog, branch: str = None) -> None:
        """Logic separated to flatten nesting in fetch_game_manifest."""
        if not morrenus_api:
            ThemedMessageBox.critical(self, "Error", "API module missing.")
            return

        if not branch:
            branch = game_data.get("branch") or morrenus_api.get_selected_branch(app_id)

        download_only = game_data.get("_download_only", False)
        is_verify = _is_verify_request(game_data)
        has_dialog_spinner = bool(dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn)
        has_steam_overlay = bool(getattr(self, "_steam_tab_loading_overlay", None)) or bool(game_data.get("_dlc_only"))

        if has_steam_overlay:
            if getattr(self, "_steam_tab_loading_overlay", None):
                self._steam_tab_loading_overlay.set_label(f"Downloading manifest for {name}...")
            self._download_progress_dialog = None
        elif not download_only and not is_verify and not has_dialog_spinner:
            from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
            self._download_progress_dialog = ThemedProgressDialog(
                f"Downloading {name}...", "Cancel", 0, 0, self
            )
            self._download_progress_dialog.show()
        else:
            self._download_progress_dialog = None

        self.executor.submit(self._download_manifest_async, app_id, game_data, branch)

    def _download_manifest_async(self, app_id: str, game_data: dict, branch: str = "public") -> None:
        """Background task to download manifest."""
        try:
            if game_data.get("_require_proxy"):
                from core.tasks.smart_update_task import acquire_preparation_proxy, release_preparation_proxy

                proxy, manager, _ = acquire_preparation_proxy(True)
                try:
                    fpath, error = morrenus_api.download_manifest(
                        app_id, branch=branch, proxy_url=proxy, require_proxy=True
                    )
                finally:
                    release_preparation_proxy(manager)
            else:
                fpath, error = morrenus_api.download_manifest(app_id, branch=branch)
            self.manifest_download_complete.emit(
                str(fpath) if fpath else "", str(error) if error else "", game_data
            )
        except Exception as e:
            self.manifest_download_complete.emit("", str(e), game_data)

    def _on_manifest_download_complete(
        self, fpath: str, error: str, game_data: dict
    ) -> None:
        """Slot to handle manifest download completion."""
        appid = str(game_data.get("appid"))
        if hasattr(self, "_active_fetches"):
            self._active_fetches.discard(appid)

        if self._download_progress_dialog:
            self._download_progress_dialog.close()
            self._download_progress_dialog = None

        download_only = game_data.get("_download_only", False)

        if hasattr(self, "_configure_depots_after_download") and self._configure_depots_after_download:
            target_game = self._configure_depots_after_download
            self._configure_depots_after_download = None
            if fpath:
                appid = str(target_game.get("appid"))
                self._mark_manifest_fresh(appid, self.settings.value(f"selected_branch/{appid}", "public", type=str))
                self._show_depot_selection_dialog(fpath, target_game)
            else:
                self._dismiss_steam_loading_overlay()
                if not download_only:
                    ThemedMessageBox.critical(self, "Error", f"Failed to download manifest: {error}")
                else:
                    logger.error(f"Background manifest download failed: {error}")
            return

        if fpath:
            appid = str(game_data.get("appid"))
            self._mark_manifest_fresh(appid, game_data.get("branch") or "public")

            if download_only:
                try:
                    from core.tasks.process_zip_task import ProcessZipTask
                    zip_task = ProcessZipTask()
                    zip_task.run(fpath)
                    logger.info(f"Refetch complete: parsed zip and imported keys/token for appid {appid}")
                except Exception as e:
                    logger.error(f"Failed to parse zip and import keys/token for appid {appid}: {e}")
                
                name = game_data.get("game_name", f"App {appid}")
                ThemedMessageBox.information(self, "Refetch Manifest", f"Refetched manifest zip successfully for {name}!")
            
            if not download_only:
                try:
                    self._submit_job(fpath, game_data, self._details_dialog)
                except RuntimeError as e:
                    logger.debug(f"[Library] Could not submit the manifest job: {e}")
            elif download_only and self._details_dialog:
                try:
                    if hasattr(self._details_dialog, "validate_btn") and self._details_dialog.validate_btn:
                        self._details_dialog.validate_btn.set_loading(False)
                        self._details_dialog.validate_btn.setEnabled(True)
                    self._details_dialog._update_validate_button()
                except RuntimeError as e:
                    logger.debug(f"[Library] Could not reset the validate button: {e}")
        else:
            self._dismiss_steam_loading_overlay()
            if not download_only:
                ThemedMessageBox.critical(self, "Error", f"Failed: {error}")
            else:
                name = game_data.get("game_name", f"App {game_data.get('appid')}")
                ThemedMessageBox.critical(self, "Refetch Manifest Error", f"Failed to refetch manifest for {name}:\n{error}")
                logger.error(f"Background manifest download failed for appid {game_data.get('appid')}: {error}")
            if self._details_dialog:
                try:
                    if hasattr(self._details_dialog, "validate_btn") and self._details_dialog.validate_btn:
                        self._details_dialog.validate_btn.set_loading(False)
                        self._details_dialog.validate_btn.setEnabled(True)
                    self._details_dialog._update_validate_button()
                except RuntimeError as e:
                    logger.debug(f"[Library] Could not reset the validate button: {e}")

    def _submit_job(self, filepath: str, game_data: dict, dialog: QDialog) -> None:
        """Submit the job to the main window queue."""
        has_dialog_spinner = bool(dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn)
        is_verify = _is_verify_request(game_data)
        has_steam_overlay = bool(getattr(self, "_steam_tab_loading_overlay", None)) or bool(game_data.get("_dlc_only"))

        if game_data.get("_smart_update"):
            logger.info(f"[Smart Update] _submit_job: using pre-assembled game_data, skipping zip parse for AppID {game_data.get('appid')}")
            if has_steam_overlay:
                if getattr(self, "_steam_tab_loading_overlay", None):
                    self._steam_tab_loading_overlay.set_label("Applying manifest...")
                parse_progress = None
            elif not has_dialog_spinner and not is_verify:
                from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
                parse_progress = ThemedProgressDialog("Applying manifest...", None, 0, 0, self)
                parse_progress.show()
            else:
                parse_progress = None
            self.zip_parse_complete.emit(game_data, filepath, game_data, dialog, parse_progress)
            return

        if has_steam_overlay:
            if getattr(self, "_steam_tab_loading_overlay", None):
                self._steam_tab_loading_overlay.set_label("Reading manifest...")
            parse_progress = None
        elif not has_dialog_spinner and not is_verify:
            from ui.dialogs.themed_progress_dialog import ThemedProgressDialog
            parse_progress = ThemedProgressDialog("Reading manifest...", None, 0, 0, self)
            parse_progress.show()
        else:
            parse_progress = None

        # Immutable job flag captured BEFORE dispatch: this first
        # (pre-selection) parse must not go direct when the job was
        # dispatched as required. The parser reacquires its own lease on
        # the worker thread under this bool; off-path keeps the old call.
        _first_parse_metadata = (
            {"_require_proxy": True} if game_data.get("_require_proxy") else None
        )

        def _parse_in_background():
            try:
                from core.tasks.process_zip_task import ProcessZipTask
                zip_task = ProcessZipTask()
                if _first_parse_metadata is not None:
                    parsed = zip_task.run(filepath, _first_parse_metadata)
                else:
                    parsed = zip_task.run(filepath)
            except Exception as e:
                logger.warning(f"Failed to pre-parse zip for depot selection: {e}", exc_info=True)
                parsed = None
            self.zip_parse_complete.emit(parsed, filepath, game_data, dialog, parse_progress)

        self.executor.submit(_parse_in_background)

    def _on_zip_parse_complete(
        self, parsed_data: object, filepath: str, game_data: dict, dialog: QDialog,
        parse_progress: object = None
    ) -> None:
        """Slot called on the main thread when background zip parsing is done."""
        appid = str(game_data.get("appid"))
        # The user may close (and free) the details window while this runs;
        # every later branch only needs to know it is gone.
        if dialog is not None:
            try:
                from PyQt6 import sip
                deleted = sip.isdeleted(dialog)
            except Exception:
                deleted = False
            if deleted:
                dialog = None
        if hasattr(self, "_active_fetches"):
            self._active_fetches.discard(appid)
        if parse_progress is not None:
            try:
                parse_progress.close()
            except Exception as e:
                logger.debug(f"[Library] Could not close the parse progress dialog: {e}")

        if not parsed_data:
            self._dismiss_steam_loading_overlay()
            logger.warning(f"Failed to parse manifest for {appid}")
            if dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn:
                dialog.validate_btn.set_loading(False)
                dialog.validate_btn.setEnabled(True)
            return

        is_verify = _is_verify_request(game_data)
        verify_targets = {
            str(did): str(gid)
            for did, gid in (game_data.get("_verify_target_gids") or {}).items()
        }
        if is_verify and not verify_targets:
            self._dismiss_steam_loading_overlay()
            ThemedMessageBox.warning(
                self,
                "Verify Failed",
                "The verify plan did not include the installed depot targets. "
                "Cancel and run Verify again.",
            )
            self._cancel_verify_fetch(appid, dialog)
            return
        target_branch = game_data.get("branch") or (parsed_data.get("branch") if isinstance(parsed_data, dict) else "public") or "public"
        metadata = dict(game_data)
        metadata.update({
            "appid": game_data.get("appid"),
            "library_path": game_data.get("library_path"),
            "install_path": game_data.get("install_path"),
            "game_name": game_data.get("game_name", "Unknown"),
            "job_type": "verify" if is_verify else "download",
            "branch": target_branch,
        })
        if game_data.get("_verify_installed"):
            # Enrichment may describe the live branch, not this installed snapshot.
            parsed_data = dict(parsed_data, buildid=game_data.get("buildid", ""))
        elif isinstance(parsed_data, dict) and parsed_data.get("buildid") and not game_data.get("_is_rollback"):
            metadata["buildid"] = str(parsed_data["buildid"])

        if game_data.get("_is_rollback"):
            metadata["_is_rollback"] = True
            metadata["job_type"] = "verify"

        if verify_targets:
            from core.verify_flow import read_bundle_gids
            actual = read_bundle_gids(filepath)
            invalid = sorted(did for did, gid in verify_targets.items() if actual.get(str(did)) != str(gid))
            if invalid:
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(self, "Verify Failed", "Required manifest(s) missing or stale: " + ", ".join(invalid))
                self._cancel_verify_fetch(appid, dialog)
                return

        if parsed_data:
            is_smart = parsed_data.get("_smart_update") or game_data.get("_smart_update")
            if is_smart:
                logger.info(f"[Smart Update] Skipping Stage 2 manifest verification for AppID {game_data.get('appid')} (trust PICS)")
            else:
                from utils.manifest_verifier import verify_extracted_zip_manifest
                appid = str(game_data.get("appid"))
                # Verifying the installed manifests must not be treated as an
                # update: identical manifests are the expected outcome.
                is_update = bool(
                    not is_verify and game_data.get("update_status") == "update_available"
                )
                expected_gids = verify_targets or game_data.get("_live_gids")
                is_valid_stage2, warning_reason = verify_extracted_zip_manifest(
                    appid, parsed_data, is_update=is_update, expected_gids=expected_gids,
                    require_expected=bool(verify_targets),
                )
                if verify_targets and not is_valid_stage2:
                    self._dismiss_steam_loading_overlay()
                    ThemedMessageBox.warning(self, "Verify Failed", warning_reason)
                    self._cancel_verify_fetch(appid, dialog)
                    return

                should_warn = bool(not game_data.get("_is_rollback") and not is_valid_stage2)
                source_label = (
                    game_data.get("_manifest_source_label")
                    or "the configured manifest provider"
                )

                if should_warn:
                    msg = (
                        f"ASSella detected that the manifest is older than the latest Steam version.\n\n"
                        f"Reason: {warning_reason}\n\n"
                        f"This usually means {source_label} has not yet ingested the latest Steam update.\n\n"
                        "Do you want to continue with this version anyway?"
                    )
                    btn = ThemedMessageBox.warning(
                        self,
                        "Manifest Outdated",
                        msg,
                        ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
                        ThemedMessageBox.StandardButton.No
                    )
                    if btn != ThemedMessageBox.StandardButton.Yes:
                        logger.info("User aborted task due to post-download manifest mismatch")
                        self._cancel_verify_fetch(appid, dialog)
                        return

        # A rebuilt manifest-only bundle has no LUA/depot list, so there is no
        # dialog selection to compare. The installed targets *are* the plan;
        # seed the metadata instead of rejecting the bundle at the final gate.
        if is_verify and verify_targets and not (parsed_data and parsed_data.get("depots")):
            metadata["selected_depots_list"] = list(verify_targets)
            metadata["manifest_overrides"] = dict(verify_targets)

            # This branch skips the depot dialog, which is normally where the
            # locked destination is resolved. Require BOTH a valid locked
            # library root AND a real existing game directory on disk so a
            # manifest-only verify cannot run against an uninstalled folder or
            # global depots/{appid}.depot fallback.
            from ui.dialogs.storage_lock import resolve_locked_target

            verified_dir = _resolve_verify_install_dir(self, appid, metadata)
            install_path = metadata.get("install_path") or metadata.get("library_path")
            locked_library = (
                resolve_locked_target(self, appid, install_path, [], True)
                if verified_dir
                else None
            )
            if not locked_library:
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(
                    self,
                    "Verify Failed",
                    "Cannot confirm the installed game location for this verify. "
                    "Rescan the game library and try again.",
                )
                self._cancel_verify_fetch(appid, dialog)
                return
            metadata["install_path"] = verified_dir
            metadata["library_path"] = locked_library

        _dialog_require = bool(game_data.get("_require_proxy")) or bool(
            parsed_data.get("_require_proxy") if isinstance(parsed_data, dict) else False
        )
        _rec_patch_depots: dict = {}
        _snapshot_applied = False

        def _refuse_unavailable_recommended() -> bool:
            self._reset_smart_button(dialog, app_id=appid)
            self._dismiss_steam_loading_overlay()
            ThemedMessageBox.warning(
                self,
                "Recommended Build Unavailable",
                "No locally cached depot overrides exist for the "
                "recommended build, and resolving them needs a "
                "network lookup that is unavailable under this "
                "job's required Stealth route. The update was "
                "not queued. Retry the update without the "
                "recommended build.",
            )
            return True

        def _freeze_required_auto_snapshot(_selected):
            """Freeze a required NO-DIALOG selection from prepared carriers.

            The recommended pin (when present) is materialized as a
            virtual highest carrier carrying its resolved local overrides,
            so shared build qualification excludes old-build targets for
            uncovered IDs instead of falling back to them. Returns the
            frozen snapshot, or None after an actionable refusal.
            """
            from utils.download_selection import (
                build_selection_snapshot,
                freeze_accepted_selection,
            )

            _virtual = {}
            if game_data.get("_pin_build") and game_data.get("_recommended_build_id"):
                # SteamDB cache rows are depot-metadata dicts
                # ({"manifest_id": gid, ...}), not a gid map: normalize
                # to the gid map the shared snapshot contract consumes.
                # Other raw values pass through untouched so malformed
                # entries still fail shared validation closed.
                _raw_rec = (
                    _rec_patch_depots or game_data.get("_rec_overrides") or {}
                )
                _rec_gids = {}
                if isinstance(_raw_rec, dict):
                    for _did, _val in _raw_rec.items():
                        _gid = (
                            _val.get("manifest_id")
                            if isinstance(_val, dict)
                            else _val
                        )
                        if _gid is not None:
                            _rec_gids[str(_did)] = _gid
                _virtual = {
                    "branch": target_branch,
                    "buildid": game_data["_recommended_build_id"],
                    "pinned_build_id": game_data["_recommended_build_id"],
                    "_pin_build": True,
                    "manifest_overrides": _rec_gids,
                }
            try:
                _input_snap = (
                    build_selection_snapshot(game_data, parsed_data, _virtual)
                    if _virtual
                    else build_selection_snapshot(game_data, parsed_data)
                )
            except ValueError:
                self._reset_smart_button(dialog, app_id=appid)
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(
                    self,
                    "Accepted Selection Unavailable",
                    "The prepared manifest targets for this job are "
                    "malformed, so the selection cannot be validated under "
                    "the required Stealth route. The update was not queued.",
                )
                return None
            _wanted = [str(d) for d in (_selected or [])]
            _subset = {
                d: _input_snap["targets"][d]
                for d in dict.fromkeys(_wanted)
                if d in _input_snap["targets"]
            }
            if len(_subset) != len(set(_wanted)):
                _missing = [d for d in dict.fromkeys(_wanted) if d not in _subset]
                self._reset_smart_button(dialog, app_id=appid)
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(
                    self,
                    "Accepted Selection Unavailable",
                    f"Depot(s) {', '.join(_missing)} have no validated target "
                    "in the prepared job under the required Stealth route. "
                    "The update was not queued.",
                )
                return None
            try:
                return freeze_accepted_selection(
                    branch=_input_snap["branch"],
                    targets=_subset,
                    build_id=_input_snap["build_id"],
                    pinned=_input_snap["pinned"],
                    require_proxy=True,
                )
            except ValueError:
                self._reset_smart_button(dialog, app_id=appid)
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(
                    self,
                    "Build Identity Unavailable",
                    "The build ID for this selection is not known from the "
                    "prepared job, so it cannot be stamped under the "
                    "required Stealth route. The update was not queued.",
                )
                return None

        if parsed_data and parsed_data.get("depots"):
            from ui.dialogs.depotselection import DepotSelectionDialog
            from utils.settings import get_settings
            settings = get_settings()
            depots = parsed_data.get("depots")
            appid = str(parsed_data["appid"])
            game_info = (metadata or {}).get("game_data") or {}

            is_dlc_only = bool(game_data.get("_dlc_only") or game_data.get("_lock_dlc_only"))
            selection = self._resolve_depot_selection(
                appid=appid,
                depots=depots,
                parsed_data=parsed_data,
                installed_depots=game_info.get("installed_depots"),
                is_verify=is_verify,
                is_dlc_only=is_dlc_only,
            )
            selected_depots = selection.selected_depots
            cached_selected = selection.cached_selected
            if is_verify and verify_targets:
                # Show the installed targets pre-ticked; a different selection
                # is rejected by the equality gate below.
                cached_selected = list(verify_targets)
            config_only_saved = False

            # Recommended-build target resolution, owned ONCE here for
            # every pinning path below (prompt dialog, auto-skip, and the
            # remembered-selection queue pin): a required job may pin the
            # recommended build only with accurate LOCAL overrides
            # (game_data rec overrides or the SteamDB local cache).
            _rec_bid = game_data.get("_recommended_build_id")
            _will_pin_recommended = bool(
                _rec_bid
                and (
                    game_data.get("_pin_build")
                    or (selection.should_prompt and not selection.auto_skip)
                )
            )
            if _dialog_require and _will_pin_recommended:
                _rec_patch_depots = dict(game_data.get("_rec_overrides") or {})
                if not _rec_patch_depots:
                    try:
                        from core.steamdb_scraper import SteamDBBuildsCache

                        _rec_patch_depots = (
                            SteamDBBuildsCache().get_build_depots(_rec_bid) or {}
                        )
                    except Exception as _e:
                        logger.warning(
                            f"Failed to resolve SteamDB depots for {_rec_bid}: {_e}"
                        )
                        _rec_patch_depots = {}
                if not _rec_patch_depots and _refuse_unavailable_recommended():
                    return

            if _dialog_require and not (
                selection.should_prompt and not selection.auto_skip
            ):
                _frozen_auto = _freeze_required_auto_snapshot(
                    list(selected_depots or [])
                )
                if _frozen_auto is None:
                    return
                from utils.download_selection import apply_accepted_selection

                metadata = apply_accepted_selection(metadata, _frozen_auto)
                _snapshot_applied = True
                settings.setValue(
                    f"pin_build/{appid}", True if _frozen_auto.get("pinned") else False
                )

            if selection.should_prompt and not selection.auto_skip:
                self._dismiss_steam_loading_overlay()
                parent_widget = self if isinstance(self, QWidget) else getattr(self, "main_window", None)
                is_installed = bool(game_info.get("library_path") or game_info.get("install_path") or is_verify or game_data.get("_lock_storage"))
                lock_storage = bool(is_installed or game_data.get("_lock_storage"))
                lock_dlc_only = bool(game_data.get("_lock_dlc_only"))
                dlc_only_mode = bool(game_data.get("_dlc_only") or lock_dlc_only)

                is_atom_dlc = bool(game_data.get("_is_atom_dlc"))
                if is_atom_dlc:
                    # Config-only setup in the same panel as Game Details > Depots
                    from ui.dialogs.atom_dlc_setup_dialog import AtomDlcSetupDialog
                    accent_color = getattr(self, "accent_color", "#6c5ce7")
                    atom_dlg = AtomDlcSetupDialog(
                        parent=parent_widget,
                        app_id=parsed_data["appid"],
                        game_name=parsed_data.get("game_name") or game_data.get("name") or game_info.get("name") or f"App {parsed_data['appid']}",
                        accent_color=accent_color,
                        discovery=game_data.get("_dlc_discovery"),
                        manifest_data=parsed_data,
                        cached_selected_depots=cached_selected,
                        require_proxy=bool(
                            parsed_data.get("_require_proxy")
                            or game_data.get("_require_proxy")
                        ),
                    )
                    atom_dlg.exec()
                    if hasattr(self, "_active_fetches"):
                        self._active_fetches.discard(appid)
                    if dialog and hasattr(dialog, "validate_btn") and dialog.validate_btn:
                        dialog.validate_btn.set_loading(False)
                        dialog.validate_btn.setEnabled(True)
                        if hasattr(dialog, "_update_validate_button_state"):
                            dialog._update_validate_button_state()
                        elif hasattr(dialog, "_update_validate_button"):
                            dialog._update_validate_button()
                    if dialog:
                        try:
                            dialog.accept()
                        except RuntimeError as _silent_err:
                            logger.debug("[actions] _on_zip_parse_complete: ignored %s", _silent_err, exc_info=False)
                    # Config-only setup queued nothing: embedded lands Home.
                    self._embedded_accept_target = "home"
                    try:
                        self.accept()
                    except RuntimeError as _silent_err:
                        logger.debug("[actions] _on_zip_parse_complete: ignored %s", _silent_err, exc_info=False)
                    return

                _dialog_targets = _job_manifest_targets(parsed_data, game_data)
                _dlg_lib_path = (
                    game_info.get("library_path")
                    or game_data.get("library_path")
                    or game_info.get("install_path")
                    or game_data.get("install_path")
                )
                if lock_storage and not _dlg_lib_path:
                    try:
                        from utils.game_modes import resolve_installed_game_location

                        _resolved_loc = resolve_installed_game_location(appid, game_info or game_data)
                        if _resolved_loc:
                            _dlg_lib_path = _resolved_loc.get("library_path") or _resolved_loc.get("install_path")
                    except Exception as _loc_err:
                        logger.debug(f"[Library] Fallback locked install path lookup failed for {appid}: {_loc_err}")
                depot_dialog = DepotSelectionDialog(
                    parsed_data["appid"],
                    parsed_data.get("game_name", ""),
                    depots,
                    parsed_data.get("header_url"),
                    parent_widget,
                    branch=_dialog_targets["branch"],
                    require_proxy=_dialog_require,
                    manifest_targets=_dialog_targets,
                    branches=parsed_data.get("branches") or game_data.get("branches"),
                    selected_depots=cached_selected,
                    is_single_depot=(len(depots) == 1 and not parsed_data.get("_smart_discovered")),
                    missing_hubcap_depots=parsed_data.get("missing_depots_from_hubcap"),
                    missing_depots_info=parsed_data.get("missing_depots_info"),
                    library_path=_dlg_lib_path,
                    refetched_depots=game_data.get("_recovered_depot_ids") or parsed_data.get("refetched_depots"),
                    current_build_id=str(_dialog_targets.get("build_id") or ("" if _dialog_require else (parsed_data.get("buildid") or (game_info.get("buildid") if isinstance(game_info, dict) else "") or ""))).strip(),
                    lock_storage=lock_storage,
                    dlc_only_mode=dlc_only_mode,
                    lock_dlc_only=lock_dlc_only,
                    dlc_catalog=game_data.get("_dlc_catalog") or {},
                    editions=parsed_data.get("editions") or game_data.get("editions"),
                    is_atom_mode=bool(game_data.get("_is_atom_dlc")),
                    operation=_library_depot_operation(game_data, is_verify=is_verify),
                )

                # Apply recommended build selection if set. Under a
                # required route the overrides were resolved once above
                # (non-empty, or this entry already refused).
                if game_data.get("_recommended_build_id"):
                    rec_bid = game_data["_recommended_build_id"]
                    if _dialog_require:
                        patch_depots = dict(_rec_patch_depots)
                    else:
                        patch_depots = game_data.get("_rec_overrides") or {}
                        if not patch_depots:
                            try:
                                from core.steamdb_scraper import SteamDBBuildsCache, SteamDBScraper
                                cache = SteamDBBuildsCache()
                                c_depots = cache.get_build_depots(rec_bid)
                                if c_depots:
                                    patch_depots = c_depots
                                else:
                                    patch_depots = SteamDBScraper().get_patch_depots(rec_bid) or {}
                            except Exception as _e:
                                logger.warning(f"Failed to resolve SteamDB depots for {rec_bid}: {_e}")
                    depot_dialog._apply_build_selection(rec_bid, patch_depots)

                if depot_dialog.exec():
                    _accepted_snapshot = None
                    if _dialog_require:
                        _accepted_snapshot = (
                            depot_dialog.get_accepted_selection()
                            if hasattr(depot_dialog, "get_accepted_selection")
                            else None
                        )
                        if _accepted_snapshot is None:
                            self._reset_smart_button(dialog, app_id=appid)
                            self._dismiss_steam_loading_overlay()
                            ThemedMessageBox.warning(
                                self,
                                "Accepted Selection Unavailable",
                                "The selection dialog did not produce a validated "
                                "accepted selection under the required Stealth "
                                "route. The update was not queued.",
                            )
                            return
                    selected_depots = (
                        list(_accepted_snapshot["targets"].keys())
                        if _accepted_snapshot is not None
                        else depot_dialog.get_selected_depots()
                    )
                    selected_dlc_data = depot_dialog.get_selected_dlc_data()
                    metadata["selected_dlc_appids"] = list(selected_dlc_data.keys())
                    selected_storage = depot_dialog.get_selected_storage()
                    if selected_storage:
                        metadata["library_path"] = selected_storage
                        if hasattr(depot_dialog, "should_remember_storage") and depot_dialog.should_remember_storage():
                            from utils.library_choice import remember_library

                            remember_library(selected_storage, settings)
                            logger.info(f"[LibraryActions] Remembered default storage library: {selected_storage}")

                    if _accepted_snapshot is not None:
                        from utils.download_selection import apply_accepted_selection

                        metadata = apply_accepted_selection(metadata, _accepted_snapshot)
                        _snapshot_applied = True
                        if appid:
                            settings.setValue(
                                f"pin_build/{appid}",
                                True if _accepted_snapshot.get("pinned") else False,
                            )
                    elif hasattr(depot_dialog, "is_build_pinned") and depot_dialog.is_build_pinned():
                        pinned_bid = depot_dialog.get_selected_build()
                        metadata["pin_build"] = True
                        metadata["pinned_build_id"] = pinned_bid
                        metadata["buildid"] = pinned_bid
                        metadata["is_rollback"] = True
                        if appid:
                            settings.setValue(f"pin_build/{appid}", True)
                            logger.info(f"Pinned build {pinned_bid} for AppID {appid} in library actions")

                    wrote_config = getattr(depot_dialog, "get_config_written", None)
                    already_saved = bool(wrote_config()) if callable(wrote_config) else False
                    if not selected_depots and is_dlc_only and not already_saved:
                        # The user confirmed DLC mode with nothing ticked: the
                        # DLCs exist but have no depot to download.
                        config_only_saved = self._save_config_only_dlc_mode(
                            appid, game_data, depot_dialog
                        )

                    if _accepted_snapshot is None and hasattr(depot_dialog, "get_manifest_overrides"):
                        overrides = depot_dialog.get_manifest_overrides()
                        if overrides:
                            metadata["manifest_overrides"] = overrides

                    if hasattr(depot_dialog, "depots") and isinstance(depot_dialog.depots, dict):
                        if "depots" not in metadata or not isinstance(metadata["depots"], dict):
                            metadata["depots"] = {}
                        metadata["depots"].update(depot_dialog.depots)

            if game_data.get("_pin_build") and not _snapshot_applied:
                rec_bid = game_data.get("_recommended_build_id")
                if rec_bid:
                    if (
                        _dialog_require
                        and not _rec_patch_depots
                        and not game_data.get("_rec_overrides")
                        and not metadata.get("manifest_overrides")
                    ):
                        # Same single resolution owner as above: no accurate
                        # local overrides anywhere for this pin.
                        if _refuse_unavailable_recommended():
                            return
                    metadata["pin_build"] = True
                    metadata["pinned_build_id"] = rec_bid
                    metadata["buildid"] = rec_bid
                    metadata["is_rollback"] = True
                    if appid:
                        settings.setValue(f"pin_build/{appid}", True)
                if _dialog_require and _rec_patch_depots:
                    metadata.setdefault("manifest_overrides", {}).update(_rec_patch_depots)
                elif game_data.get("_rec_overrides"):
                    metadata.setdefault("manifest_overrides", {}).update(game_data["_rec_overrides"])

            if selected_depots and parsed_data.get("_smart_discovered") and not (
                _snapshot_applied or metadata.get("pin_build") or metadata.get("_pin_build")
            ):
                # New choices were not part of the pre-generated update ZIP. Bind
                # their exact live GIDs for the normal per-depot acquisition path.
                added = set(map(str, selected_depots)).intersection(parsed_data["_smart_discovered"])
                for did in added:
                    info = depots.get(did) or parsed_data.get("missing_depots_info", {}).get(did, {})
                    gid = str(info.get("manifest_id") or "")
                    if not gid.isdecimal() or not int(gid):
                        self._smart_update_failed(name=game_data.get("game_name", appid), dialog=dialog,
                                                  message=f"No manifest for selected depot {did}.", app_id=appid)
                        return
                    metadata.setdefault("manifest_overrides", {})[did] = gid

            if selected_depots and verify_targets:
                if set(map(str, selected_depots)) != set(verify_targets):
                    self._dismiss_steam_loading_overlay()
                    ThemedMessageBox.warning(self, "Verify Failed", "The depot selection changed. Verify requires all installed target depots.")
                    self._cancel_verify_fetch(appid, dialog)
                    return
                metadata["manifest_overrides"] = dict(verify_targets)

            if selected_depots:
                metadata["selected_depots_list"] = selected_depots
                try:
                    from managers.db_manager import DatabaseManager
                    db = DatabaseManager()
                    for s_did in selected_depots:
                        db.clear_missing_hubcap_depot(appid, str(s_did))
                except Exception as e:
                    logger.debug(f"[Library] Could not clear recovered-depot records for {appid}: {e}")
                all_depots_dict = depot_dialog.depots if ('depot_dialog' in locals() and hasattr(depot_dialog, "depots")) else depots
                save_depot_selection(appid, selected_depots, all_depots_dict, settings)
            else:
                self._dismiss_steam_loading_overlay()
                if config_only_saved:
                    logger.info("DLC mode saved for %s without a download.", appid)
                else:
                    logger.info("User cancelled depot selection.")
                self._cancel_verify_fetch(appid, dialog)
                return

        if verify_targets:
            if set(map(str, metadata.get("selected_depots_list") or [])) != set(verify_targets):
                self._dismiss_steam_loading_overlay()
                ThemedMessageBox.warning(self, "Verify Failed", "Cannot verify the complete installed depot selection.")
                self._cancel_verify_fetch(appid, dialog)
                return
            metadata["manifest_overrides"] = dict(verify_targets)

        self._dismiss_steam_loading_overlay()

        # If AT0-M DLC mode was chosen or registered, do NOT submit to ASSella download queue
        is_atom_dlc = bool(game_data.get("_is_atom_dlc"))
        if is_atom_dlc or ('depot_dialog' in locals() and getattr(depot_dialog, "_atom_registered", False)):
            logger.info("AT0-M DLC registration completed for AppID %s; skipping downloader job queue.", appid)
            if hasattr(self, "_active_fetches"):
                self._active_fetches.discard(appid)
            if dialog:
                try:
                    dialog.accept()
                except RuntimeError as e:
                    logger.debug(f"[Library] Could not close the details dialog: {e}")
            # Registration queued no downloader job: embedded lands Home.
            self._embedded_accept_target = "home"
            try:
                self.accept()
            except RuntimeError as e:
                logger.debug(f"[Library] Could not close the dialog: {e}")
            return

        self.main_window.job_queue.add_job(filepath, metadata)
        if dialog:
            try:
                dialog.accept()
            except RuntimeError as e:
                logger.debug(f"[Library] Could not close the details dialog: {e}")
        # A job was just queued above: embedded lands on Downloads.
        self._embedded_accept_target = "downloads"
        try:
            self.accept()
        except RuntimeError as e:
            logger.debug(f"[Library] Could not close the dialog: {e}")
