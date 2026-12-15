import logging
import threading
import zipfile
from pathlib import Path

from PyQt6.QtCore import Q_ARG, QMetaObject, Qt, pyqtSlot

from ui.dialogs.themed_message_box import ThemedMessageBox
from utils.depot_selection_store import (
    clear_depot_selection,
    load_depot_selection,
    save_depot_selection,
)

logger = logging.getLogger(__name__)

# How long Update All waits for the user to answer a depot-selection dialog
# before giving up on that game. Must comfortably exceed human reaction time —
# a short wait returns while the dialog is still open, which silently skips the
# game while leaving a stale dialog on screen.
DIALOG_WAIT_SECONDS = 300


class MainWindowUpdateAllMixin:
    """Mixin handling Update All batch flows, AT0-M key syncing, and legacy FAB positioning."""

    def position_update_all_btn(self) -> None:
        """Legacy floating-button placement, kept for existing callers.

        The Check again / Update all pills now live in the Home pager
        row (or the Pending updates heading on bare windows), so manual
        ``move()`` placement must not run for them — Qt layouts own
        their geometry. This only positions buttons that are in no
        layout at all (legacy floating mode).
        """
        if hasattr(self, "simplified_terminal") and self.simplified_terminal:
            term = self.simplified_terminal

            # Headline pager-row pills are layout-managed: never move them.
            pager_layout = getattr(self, "pager_row_layout", None)
            if pager_layout is not None:
                for btn in (
                    getattr(term, "update_all_btn", None),
                    getattr(term, "refresh_updates_btn", None),
                ):
                    if btn is not None and pager_layout.indexOf(btn) >= 0:
                        return

            # Inline heading actions are layout-managed: never move them.
            panel_mid = getattr(term, "panel_mid", None)
            if panel_mid is not None:
                panel_layout = panel_mid.layout()
                if panel_layout is not None:
                    for btn in (
                        getattr(term, "update_all_btn", None),
                        getattr(term, "refresh_updates_btn", None),
                    ):
                        if btn is not None and panel_layout.indexOf(btn) >= 0:
                            return
            if getattr(term, "_actions_inline", False):
                return

            # Don't reposition FABs when the active-job view is shown —
            # panel_mid has zero/altered geometry then, causing incorrect placement.
            if hasattr(term, "layout") and term.layout.currentIndex() != 0:
                return

            if not hasattr(term, "panel_mid") or not term.panel_mid:
                return

            w = term.panel_mid.width()
            h = term.panel_mid.height()
            if w < 50 or h < 50:
                return

            # Position refresh button
            if hasattr(term, "refresh_updates_btn") and term.refresh_updates_btn:
                # If update_all_btn is visible, place refresh to its left
                if hasattr(term, "update_all_btn") and term.update_all_btn and term.update_all_btn.isVisible():
                    term.update_all_btn.adjustSize()
                    x_update = max(8, w - term.update_all_btn.width() - 16)
                    y_update = max(8, h - term.update_all_btn.height() - 16)
                    term.update_all_btn.move(x_update, y_update)
                    term.update_all_btn.raise_()

                    x_refresh = max(8, x_update - 36 - 8)
                    y_refresh = max(8, h - 36 - 16)
                    term.refresh_updates_btn.move(x_refresh, y_refresh)
                else:
                    x_refresh = max(8, w - 36 - 16)
                    y_refresh = max(8, h - 36 - 16)
                    term.refresh_updates_btn.move(x_refresh, y_refresh)

                term.refresh_updates_btn.raise_()

    def force_check_all_updates(self) -> None:
        """Forces a clean re-check of updates for all games, ignoring cache."""
        # Guard: don't allow update check while Update All is actively queueing
        if getattr(self, "_update_all_running", False):
            logger.info("Update All is running — ignoring manual update check request")
            # Visible feedback instead of a silently inert click.
            pager = getattr(self, "status_pager", None)
            if pager is not None and hasattr(pager, "set_status"):
                try:
                    pager.set_status("Update All is running — update check skipped")
                except Exception:
                    logger.debug("[UpdateAll] Could not show skipped-check notice", exc_info=True)
            return
        if self.game_manager:
            logger.info("Forcing full updates check for all games (bypassing cache)")
            # Feedback starts at the click: the manager may take its
            # early-exit path (no started signal, AT0-M tail behind
            # update_checks_finished), which must not look silent.
            term = getattr(self, "simplified_terminal", None)
            begin = getattr(term, "_begin_refresh_check", None) if term is not None else None
            if callable(begin):
                begin()
            elif term is not None and getattr(term, "refresh_updates_btn", None):
                term.refresh_updates_btn.set_loading(True)
            # Reset 'up_to_date' / 'cannot_determine' / 'checking' games to 'checking'
            # so they are re-queried. Games already marked 'update_available' are
            # intentionally left intact so the pending-updates list stays populated
            # during the refresh — cache acts as a display layer throughout.
            # 'standalone' installs are never re-queried, so resetting them would
            # leave them stuck on 'checking'.
            for g in self.game_manager.games:
                if g.get("update_status") in ("update_available", "standalone"):
                    continue
                g["update_status"] = "checking"
            self.game_manager.library_updated.emit()

            # Start checks with force_refresh = True so update_available games are
            # re-verified too, even though we kept their visual status intact above.
            self.game_manager.check_game_updates_async(force_refresh=True)

    def sync_at0m_keys(self, appid: str) -> None:
        """Syncs the Hubcap decryption keys of a Steam-managed (AT0-M) game.

        ASSella never downloads an AT0-M game - Steam does. What ASSella does
        is make sure SLSsteam holds the decryption keys of the depots the game
        needs, so Steam can actually decrypt them.
        """
        appid = str(appid)
        running = getattr(self, "_at0m_key_syncs_running", None)
        if running is None:
            running = set()
            self._at0m_key_syncs_running = running
        if appid in running:
            logger.info(f"[AT0-M] A key sync for {appid} is already running.")
            return

        gm = self.game_manager
        game = gm.get_game(appid) if gm else None
        name = (game or {}).get("game_name") or f"App {appid}"

        running.add(appid)
        self._refresh_at0m_sync_rows()

        def _worker():
            try:
                from managers.at0m_update_checker import At0mUpdateChecker
                ok, message = At0mUpdateChecker.get_instance().sync_keys(appid)
            except Exception as e:
                logger.error(f"[AT0-M] Key sync failed for {appid}: {e}", exc_info=True)
                ok, message = False, str(e)
            self._main_thread_callable.emit(
                lambda: self._on_at0m_key_sync_finished(appid, ok, message, name)
            )

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_at0m_sync_rows(self) -> None:
        """Repaints the pending-updates list so a running sync shows as busy."""
        if hasattr(self, "simplified_terminal") and self.simplified_terminal:
            self.simplified_terminal.update_stats(immediate=True)

    def _on_at0m_key_sync_finished(self, appid: str, ok: bool, message: str, name: str) -> None:
        """Reports the outcome of a key sync to the user."""
        running = getattr(self, "_at0m_key_syncs_running", None)
        if running is not None:
            running.discard(str(appid))

        if ok:
            if hasattr(self, "status_pager") and self.status_pager:
                self.status_pager.set_status(f"KEYS SYNCED · {name}")
            ThemedMessageBox.information(self, "Keys Synced", message)
        else:
            logger.warning(f"[AT0-M] Key sync failed for {name}: {message}")
            ThemedMessageBox.warning(self, "Key Sync Failed", message)

        self._refresh_at0m_sync_rows()

    @pyqtSlot(str)
    def _show_key_sync_notice(self, names_text: str) -> None:
        """Tells the user that the keys are in place but Steam does the download."""
        ThemedMessageBox.information(
            self,
            "Keys Synced",
            f"Keys synced for:\n{names_text}\n\n"
            f"Launch or update the game(s) in Steam to finish.",
        )

    def run_update_all_flow(self) -> None:
        """Flow for updating all games that have update_available status."""
        # Guard: prevent re-entrancy if a cycle is already running
        if getattr(self, "_update_all_running", False):
            return
        # Guard: don't start Update All while an update check is still running
        gm = self.game_manager
        if gm and (getattr(gm, "manifest_check_task", None) is not None or getattr(gm, "manifest_check_runner", None) is not None):
            ThemedMessageBox.information(
                self,
                "Update Check Running",
                "Please wait for the update check to finish before queuing updates.",
            )
            return
        self._update_all_running = True

        if not self.game_manager:
            self._update_all_running = False
            return

        games = self.game_manager.get_all_games()
        updateable_games = []
        at0m_key_games = []
        from utils.game_modes import is_atom_managed
        for g in games:
            if g.get("update_status") == "update_available":
                appid = str(g.get("appid", ""))
                if self.settings.value(f"exclude_from_update_all/{appid}", False, type=bool):
                    continue
                if self.settings.value(f"pin_build/{appid}", False, type=bool):
                    continue
                if is_atom_managed(g):
                    # Steam-managed games are downloaded by Steam, never by
                    # DepotDownloader. All ASSella does is sync the keys.
                    at0m_key_games.append(g)
                else:
                    updateable_games.append(g)

        if not updateable_games and not at0m_key_games:
            self._update_all_running = False
            ThemedMessageBox.information(
                self,
                "No Updates Available",
                "All games in your library are up to date!",
            )
            return

        total = len(updateable_games) + len(at0m_key_games)

        # --- Immediate feedback: update button before the thread even starts ---
        self._set_update_all_btn_preparing(0, total)

        # Enqueue all updates directly on a background thread (no intermediate dialog)
        def _do_update_all():
            from core import morrenus_api as _api
            from core.tasks.process_zip_task import ProcessZipTask
            from ui.dialogs.gamelibrary import format_game_display_name
            from utils.settings import get_settings
            from utils.download_selection import (
                apply_accepted_selection,
                build_selection_snapshot,
                freeze_accepted_selection,
            )

            settings = get_settings()
            queued = 0
            skipped_names = []
            synced_names = []
            key_processed = 0

            # --- Phase 1: sync the keys of the Steam-managed games ---
            # Steam downloads those games itself, so all ASSella can do is
            # make sure SLSsteam holds the decryption keys.
            if at0m_key_games:
                from managers.at0m_update_checker import At0mUpdateChecker
                checker = At0mUpdateChecker.get_instance()
                for key_game in at0m_key_games:
                    key_appid = str(key_game.get("appid", "0"))
                    key_name = format_game_display_name(key_game)
                    self._set_update_all_btn_preparing(
                        key_processed, total, current_name=key_name
                    )
                    logger.info(f"[Update All] Syncing keys for {key_name} ({key_appid})...")
                    try:
                        ok, message = checker.sync_keys(key_appid)
                    except Exception as e:
                        logger.error(f"[Update All] Key sync failed for {key_name}: {e}")
                        ok, message = False, str(e)
                    key_processed += 1
                    if ok:
                        synced_names.append(key_name)
                        logger.info(f"[Update All] Keys synced for {key_name}")
                    else:
                        logger.warning(f"[Update All] Key sync failed for {key_name}: {message}")
                        skipped_names.append(key_name)

            for idx, game_data in enumerate(updateable_games):
                appid = str(game_data.get("appid", "0"))
                name = format_game_display_name(game_data)
                update_status = game_data.get("update_status")
                self._set_update_all_btn_preparing(key_processed + idx, total, current_name=name)
                logger.info(f"[Update All] Preparing {name} ({idx + 1}/{total})...")
                try:
                    local_path = None
                    branch = _api.get_selected_branch(appid)
                    fpath = _api.get_manifest_zip_path(appid, branch)

                    stamp_branch = settings.value(
                        f"manifest_is_fresh_branch/{appid}", "", type=str
                    )
                    is_fresh = bool(settings.value(
                        f"manifest_is_fresh/{appid}", False, type=bool
                    )) and (not stamp_branch or stamp_branch == branch)
                    if fpath.exists() and (update_status != "update_available" or is_fresh):
                        local_path = str(fpath)

                    parsed_data = None
                    smart_error = None
                    smart_needs_keys = False
                    from managers.depot_key_manager import DepotKeyManager
                    dkm = DepotKeyManager()

                    # Immutable per-game policy snapshot, taken once before
                    # either preparation path: SmartTask, the classic
                    # fallback lease, and the queued job's parser flag all
                    # carry this same bool (never re-read mid-game).
                    from utils.kuroko.categories import cdn_requires_route

                    job_require_proxy = cdn_requires_route(settings=settings)

                    # 1. Try Smart Update Path. It is provider-neutral and
                    # handles missing keys itself; the classic path is only a
                    # fallback when keys are genuinely unavailable, never when
                    # the configured provider failed.
                    if dkm.has_depot_keys(appid):
                        from core.tasks.smart_update_task import SmartUpdateTask
                        task = SmartUpdateTask(
                            appid, name, branch=branch, require_proxy=job_require_proxy
                        )

                        def on_finished(assembled):
                            nonlocal parsed_data
                            parsed_data = assembled

                        def on_provider_error(message):
                            nonlocal smart_error
                            smart_error = str(message)

                        def on_needs_keys(_ids):
                            nonlocal smart_needs_keys
                            smart_needs_keys = True

                        task.finished.connect(on_finished)
                        task.provider_error.connect(on_provider_error)
                        task.pics_error.connect(on_provider_error)
                        task.error.connect(on_provider_error)
                        task.needs_keys.connect(on_needs_keys)
                        task.progress.connect(lambda msg: logger.info(f"[Update All] {msg}"))
                        try:
                            task.run()
                        except Exception as e:
                            smart_error = str(e)
                            logger.error(f"Smart update failed in Update All: {e}")

                        if smart_error:
                            logger.warning(
                                f"Update All: skipping {name} — Smart Update failed: {smart_error}"
                            )
                            skipped_names.append(name)
                            continue

                        if parsed_data:
                            local_path = str(fpath)
                        elif smart_needs_keys:
                            # Do not reuse a cached zip: the key sync did not
                            # produce usable keys, so force a fresh bundle.
                            local_path = None

                    # 2. Fallback to Classic Path if Smart failed or no keys
                    if not parsed_data:
                        # Ensure we have a valid classic zip (must contain .lua)
                        def zip_members(zp):
                            try:
                                with zipfile.ZipFile(zp, "r") as z:
                                    return z.namelist()
                            except Exception as e:
                                logger.debug(f"[Update All] Could not inspect zip {zp}: {e}")
                                return []

                        def is_usable_bundle(zp):
                            names = zip_members(zp)
                            return any(f.endswith(".lua") for f in names) or any(
                                f.endswith(".manifest") for f in names
                            )

                        # Same preparation lease as SmartUpdate, held across
                        # BOTH the bundle fetch and the zip parse (released
                        # in the finally after the parser completes), so no
                        # preparation network leg in this classic path can
                        # bypass the required route. Acquire failure fails
                        # closed per game (no implicit direct fetch/parse).
                        proxy_mgr = None
                        _release = None
                        try:
                            from core.tasks.smart_update_task import (
                                acquire_preparation_proxy,
                                release_preparation_proxy,
                            )
                            from utils.kuroko.redact import redact_proxy_text

                            _release = release_preparation_proxy
                            try:
                                proxy_url, proxy_mgr, require_proxy = acquire_preparation_proxy(
                                    job_require_proxy
                                )
                            except Exception as e:
                                logger.warning(
                                    "Update All: manifest download not attempted "
                                    f"for {name}: {redact_proxy_text(e)}"
                                )
                                skipped_names.append(name)
                                continue

                            if not local_path or not is_usable_bundle(local_path):
                                logger.info(f"Update All: Fetching classic manifest for {name} (branch={branch})")
                                if local_path and Path(local_path).exists():
                                    Path(local_path).unlink()  # Delete an unreadable/empty zip
                                fpath_val, error = _api.download_manifest(
                                    appid, branch=branch,
                                    proxy_url=proxy_url, require_proxy=require_proxy,
                                )
                                if error:
                                    error = redact_proxy_text(error, proxy_url=proxy_url)
                                if error or not fpath_val:
                                    logger.warning(f"Update All: manifest download failed for {name}: {error}")
                                    skipped_names.append(name)
                                    continue
                                local_path = str(fpath_val)
                                settings.setValue(f"manifest_is_fresh/{appid}", True)

                            zip_task = ProcessZipTask()
                            parse_metadata = {
                                "appid": appid,
                                "branch": branch,
                                "game_name": name,
                            }
                            if parsed_data and parsed_data.get("_live_gids"):
                                parse_metadata["_live_gids"] = dict(parsed_data["_live_gids"])
                            try:
                                parsed_data = zip_task.run(
                                    local_path, parse_metadata,
                                    proxy_url=proxy_url, require_proxy=require_proxy,
                                )
                            except Exception as e:
                                logger.error(
                                    f"Update All: Failed to process zip for {name}: "
                                    f"{redact_proxy_text(e, proxy_url=proxy_url)}"
                                )
                                skipped_names.append(name)
                                continue
                        finally:
                            if _release is not None:
                                _release(proxy_mgr)

                    metadata = dict(game_data)
                    metadata.update({
                        "appid": appid,
                        "library_path": game_data.get("library_path"),
                        "install_path": game_data.get("install_path"),
                        "game_name": name,
                        "branch": branch,
                    })
                    # Carry Smart Update's boolean route snapshot (never the
                    # URL) into the queued job so the parser reacquires its
                    # own lease on its worker instead of going direct.
                    if job_require_proxy or (
                        parsed_data and parsed_data.get("_require_proxy")
                    ):
                        metadata["_require_proxy"] = True

                    def _freeze_auto_snapshot(_selected):
                        _virtual = {}
                        if game_data.get("_pin_build") and game_data.get(
                            "_recommended_build_id"
                        ):
                            _virtual = {
                                "branch": branch,
                                "buildid": game_data["_recommended_build_id"],
                                "pinned_build_id": game_data["_recommended_build_id"],
                                "_pin_build": True,
                                "manifest_overrides": dict(
                                    game_data.get("_rec_overrides") or {}
                                ),
                            }
                        try:
                            _snap_in = (
                                build_selection_snapshot(game_data, parsed_data, _virtual)
                                if _virtual
                                else build_selection_snapshot(game_data, parsed_data)
                            )
                        except ValueError:
                            logger.warning(
                                f"Update All: prepared targets malformed for {name}; skipping"
                            )
                            return None
                        _wanted = [str(d) for d in (_selected or [])]
                        _subset = {
                            d: _snap_in["targets"][d]
                            for d in dict.fromkeys(_wanted)
                            if d in _snap_in["targets"]
                        }
                        if len(_subset) != len(set(_wanted)):
                            logger.warning(
                                f"Update All: no validated target for selected "
                                f"depot(s) of {name}; skipping"
                            )
                            return None
                        try:
                            return freeze_accepted_selection(
                                branch=_snap_in["branch"],
                                targets=_subset,
                                build_id=_snap_in["build_id"],
                                pinned=_snap_in["pinned"],
                                require_proxy=True,
                            )
                        except ValueError:
                            logger.warning(
                                f"Update All: unknown build identity for {name}; skipping"
                            )
                            return None

                    def _apply_auto_snapshot(_frozen):
                        nonlocal metadata, parsed_data
                        metadata = apply_accepted_selection(metadata, _frozen)
                        if isinstance(parsed_data, dict):
                            parsed_data = apply_accepted_selection(
                                parsed_data, _frozen
                            )
                        settings.setValue(
                            f"pin_build/{appid}",
                            True if _frozen.get("pinned") else False,
                        )

                    if parsed_data and parsed_data.get("depots"):
                        depots = parsed_data.get("depots")
                        selected_depots = None
                        selected_dlc_appids = None
                        selection = load_depot_selection(appid, settings)
                        should_prompt = True
                        prev_selected = list(selection.selected) or None

                        if selection.selected:
                            has_new_depot = any(
                                str(d) not in selection.all_available for d in depots
                            )
                            if has_new_depot:
                                # New depot added since last selection — clear cache and force re-prompt
                                logger.info(f"Update All: new depot detected for {name} (appid={appid}), prompting user")
                                clear_depot_selection(appid, settings)
                            else:
                                selected_depots = [
                                    d for d in selection.selected if d in depots
                                ]
                                if selected_depots:
                                    should_prompt = False
                                    if job_require_proxy:
                                        _frozen_auto = _freeze_auto_snapshot(
                                            selected_depots
                                        )
                                        if _frozen_auto is None:
                                            skipped_names.append(name)
                                            continue
                                        _apply_auto_snapshot(_frozen_auto)

                        if should_prompt:
                            auto_skip = settings.value("auto_skip_single_choice", True, type=bool)
                            from utils.dlc_helpers import is_dlc_only_context
                            if auto_skip and len(depots) == 1 and not is_dlc_only_context(appid):
                                selected_depots = list(depots.keys())
                                if job_require_proxy:
                                    _frozen_auto = _freeze_auto_snapshot(selected_depots)
                                    if _frozen_auto is None:
                                        skipped_names.append(name)
                                        continue
                                    _apply_auto_snapshot(_frozen_auto)
                            else:
                                # Depot dialog must run on the main thread
                                from ui.dialogs.depot_selection.operations import DepotOperation
                                from ui.dialogs.depotselection import DepotSelectionDialog
                                result_holder = [None, None, {}, None, None, False]
                                done_event = threading.Event()
                                try:
                                    _bound_snapshot = build_selection_snapshot(
                                        game_data, parsed_data
                                    )
                                except ValueError:
                                    _bound_snapshot = {
                                        "branch": str(
                                            parsed_data.get("branch") or branch or "public"
                                        ),
                                        "build_id": None,
                                        "targets": {},
                                        "require_proxy": bool(
                                            job_require_proxy
                                            or (parsed_data or {}).get("_require_proxy")
                                        ),
                                        "pinned": False,
                                    }
                                _bound_current_bid = (
                                    _bound_snapshot.get("build_id") or ""
                                    if job_require_proxy
                                    else ""
                                )

                                # Bind every loop-scoped value as a default
                                # argument. The emit below is a queued
                                # cross-thread signal, so if the wait below
                                # times out the callback can still run after this
                                # iteration has finished and the loop has moved
                                # on — a plain closure would then build the dialog
                                # from the *last* iteration's game.
                                def _show_depot_dialog(
                                    _appid=appid,
                                    _game_name=parsed_data.get("game_name", name),
                                    _depots=depots,
                                    _header_url=parsed_data.get("header_url"),
                                    _prev_selected=prev_selected,
                                    _missing_hubcap=parsed_data.get("missing_depots_from_hubcap"),
                                    _missing_info=parsed_data.get("missing_depots_info"),
                                    _refetched=parsed_data.get("refetched_depots"),
                                    _lib_path=game_data.get("library_path") or game_data.get("install_path"),
                                    _result_holder=result_holder,
                                    _done_event=done_event,
                                    _require=bool(
                                        job_require_proxy
                                        or (parsed_data or {}).get("_require_proxy")
                                    ),
                                    _manifest_targets=_bound_snapshot,
                                    _current_bid=_bound_current_bid,
                                ):
                                    try:
                                        depot_dialog = DepotSelectionDialog(
                                            _appid,
                                            _game_name,
                                            _depots,
                                            _header_url,
                                            self,
                                            selected_depots=_prev_selected,
                                            is_single_depot=(len(_depots) == 1),
                                            missing_hubcap_depots=_missing_hubcap,
                                            missing_depots_info=_missing_info,
                                            refetched_depots=_refetched,
                                            library_path=_lib_path,
                                            lock_storage=True,
                                            branch=_manifest_targets["branch"],
                                            current_build_id=_current_bid,
                                            require_proxy=_require,
                                            manifest_targets=_manifest_targets,
                                            operation=DepotOperation.INSTALL_UPDATE,
                                        )
                                        if depot_dialog.exec():
                                            _result_holder[0] = depot_dialog.get_selected_depots()
                                            _result_holder[1] = list(
                                                depot_dialog.get_selected_dlc_data().keys()
                                            )
                                            _snap_fn = getattr(
                                                depot_dialog, "get_accepted_selection", None
                                            )
                                            if callable(_snap_fn):
                                                _result_holder[2] = _snap_fn()
                                    except Exception as err:
                                        logger.error(
                                            f"Error displaying depot selection dialog for {_appid} "
                                            f"in Update All: {err}"
                                        )
                                    finally:
                                        _done_event.set()

                                self._main_thread_callable.emit(_show_depot_dialog)
                                # The dialog is modal and needs real user
                                # interaction, so this must wait far longer than
                                # a dispatch timeout. A short wait here returned
                                # before the user had chosen anything, which made
                                # the game look uncancellable-free but actually
                                # skipped it ("no depots selected") and left the
                                # dialog running against a stale iteration.
                                # Only a hard failure should give up early;
                                # otherwise wait for the user.
                                if not done_event.wait(timeout=DIALOG_WAIT_SECONDS):
                                    logger.warning(
                                        f"Update All: depot dialog for {appid} did not report back "
                                        f"within {DIALOG_WAIT_SECONDS}s; skipping this game"
                                    )
                                    selected_depots = None
                                else:
                                    selected_depots = result_holder[0]
                                    selected_dlc_appids = result_holder[1] or []
                                    if job_require_proxy and selected_depots:
                                        # Authority pair: the ONE frozen
                                        # accepted snapshot outranks the
                                        # initial job map for this queued job.
                                        _accepted_snapshot = result_holder[2]
                                        if _accepted_snapshot is None:
                                            logger.warning(
                                                f"Update All: no accepted snapshot for {name}; skipping"
                                            )
                                            skipped_names.append(name)
                                            continue
                                        metadata = apply_accepted_selection(
                                            metadata, _accepted_snapshot
                                        )
                                        if isinstance(parsed_data, dict):
                                            parsed_data = apply_accepted_selection(
                                                parsed_data, _accepted_snapshot
                                            )
                                        settings.setValue(
                                            f"pin_build/{appid}",
                                            True if _accepted_snapshot.get("pinned") else False,
                                        )
                                        selected_depots = list(
                                            _accepted_snapshot["targets"].keys()
                                        )

                        if not selected_depots:
                            logger.info(f"Update All: skipping {name} — depot selection cancelled or no depots selected")
                            skipped_names.append(name)
                            continue

                        # Persist confirmed selection
                        save_depot_selection(appid, selected_depots, depots, settings)

                        metadata["selected_depots_list"] = selected_depots
                        if selected_dlc_appids is not None:
                            metadata["selected_dlc_appids"] = selected_dlc_appids

                    self.job_queue.add_job(local_path, metadata)
                    queued += 1
                    logger.info(f"Update All queued: {name}")

                    # Update button progress after each successful queue
                    self._set_update_all_btn_preparing(key_processed + queued, total)

                except Exception as e:
                    logger.error(f"Update All failed for {name}: {e}", exc_info=True)
                    skipped_names.append(name)

            logger.info(f"[Update All]: queued {queued} of {total} games.")

            # Release guard and refresh UI
            self._update_all_running = False
            QMetaObject.invokeMethod(self, "update_dashboard_elements", Qt.ConnectionType.QueuedConnection)

            # Tell the user that the keys are in place but Steam does the download
            if synced_names:
                QMetaObject.invokeMethod(
                    self,
                    "_show_key_sync_notice",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, "\n".join(f"• {n}" for n in synced_names)),
                )

            # Notify user about any skipped games
            if skipped_names and queued == 0:
                QMetaObject.invokeMethod(
                    self,
                    "_show_update_all_skip_notice",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, "\n".join(f"• {n}" for n in skipped_names)),
                    Q_ARG(bool, True),
                    Q_ARG(bool, bool(at0m_key_games) and not updateable_games),
                )
            elif skipped_names:
                QMetaObject.invokeMethod(
                    self,
                    "_show_update_all_skip_notice",
                    Qt.ConnectionType.QueuedConnection,
                    Q_ARG(str, "\n".join(f"• {n}" for n in skipped_names)),
                    Q_ARG(bool, False),
                    Q_ARG(bool, False),
                )

        threading.Thread(target=_do_update_all, daemon=True).start()

    @pyqtSlot(object)
    def _run_on_main_thread(self, fn) -> None:
        """Slot to execute a callable on the main thread (connected via _main_thread_callable signal)."""
        try:
            fn()
        except Exception as e:
            logger.error(f"Error executing on main thread: {e}", exc_info=True)

    def _set_update_all_btn_preparing(self, done: int, total: int, current_name: str = "") -> None:
        """Thread-safe: update the Update All button to show preparation progress."""
        if threading.current_thread() is not threading.main_thread():
            QMetaObject.invokeMethod(
                self,
                "_set_update_all_btn_preparing_slot",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(int, done),
                Q_ARG(int, total),
                Q_ARG(str, current_name),
            )
        else:
            self._set_update_all_btn_preparing_slot(done, total, current_name)

    @pyqtSlot(int, int)
    @pyqtSlot(int, int, str)
    def _set_update_all_btn_preparing_slot(self, done: int, total: int, current_name: str = "") -> None:
        """Main-thread slot: keep the Update All button disabled and greyed out while queueing updates."""
        try:
            # The button lives on the dashboard widget, not on the ui_state.
            term = getattr(self, "simplified_terminal", None)
            btn = getattr(term, "update_all_btn", None) if term else None
            if btn:
                btn.setEnabled(False)
                if done < total:
                    if current_name:
                        btn.setToolTip(f"Preparing updates... ({done} of {total} ready - {current_name})")
                    else:
                        btn.setToolTip(f"Preparing updates... ({done} of {total} ready)")
                else:
                    btn.setToolTip("Queueing updates...")
        except Exception as e:
            logger.debug(f"[Update All] Could not update button preparing state: {e}")

    @pyqtSlot(str, bool)
    @pyqtSlot(str, bool, bool)
    def _show_update_all_skip_notice(self, names_text: str, all_skipped: bool, key_sync_only: bool = False) -> None:
        """Show a non-blocking notice when some games were skipped in Update All."""
        if key_sync_only:
            ThemedMessageBox.warning(
                self,
                "Update All — Keys Not Synced",
                f"The decryption keys could not be synced for:\n{names_text}\n\n"
                f"Open the game individually to retry.",
            )
        elif all_skipped:
            ThemedMessageBox.warning(
                self,
                "Update All — Manual Action Required",
                f"All pending updates were skipped because they require manual depot selection.\n\n"
                f"Please update these games individually:\n{names_text}",
            )
        else:
            ThemedMessageBox.information(
                self,
                "Update All — Some Games Skipped",
                f"Updates were queued, but the following game(s) need manual depot selection:\n\n"
                f"{names_text}\n\nOpen them individually to install the update.",
            )