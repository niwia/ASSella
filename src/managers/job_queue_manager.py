import logging
import os
import sys
import threading
import time
import uuid

from PyQt6.QtCore import Q_ARG, QMetaObject, QObject, Qt, QTimer, pyqtSlot
from ui.dialogs.themed_message_box import ThemedMessageBox

from core import steam_helpers

logger = logging.getLogger(__name__)


class JobQueueManager(QObject):
    def __init__(self, main_window):
        super().__init__(parent=main_window)
        self.main_window = main_window
        self.job_queue = []
        self.jobs_completed_count = 0
        self.steam_restart_prompt_pending = False
        self.is_showing_completion_dialog = False

    def add_workshop_job(
        self,
        wids,
        api_key,
        max_downloads,
        cellid,
        steam_integration,
        dest_path,
    ):
        """Add a Workshop job to the queue and asynchronously resolve its descriptive title."""
        display_name = f"Workshop Mod ({len(wids)} items)"
        job_id = uuid.uuid4().hex

        workshop_data = {
            "job_id": job_id,
            "wids": wids,
            "api_key": api_key,
            "max_downloads": max_downloads,
            "cellid": cellid,
            "steam_integration": steam_integration,
            "dest_path": dest_path,
            "display_name": display_name,
        }
        job = {
            "id": job_id,
            "type": "workshop",
            "metadata": {"game_name": display_name},
            "workshop_data": workshop_data,
        }
        self.job_queue.append(job)
        logger.info(
            f"Added new Workshop job '{display_name}' to queue with {len(wids)} items."
        )

        self._update_ui_state()

        if not self.main_window.task_manager.is_processing:
            logger.info("Not processing, starting new Workshop job from queue.")
            if (
                hasattr(self.main_window, "log_output")
                and self.main_window.log_output
            ):
                self.main_window.log_output.clear()
            self._start_next_job()
        else:
            logger.info("App is busy, Workshop job added to queue.")

        if wids:
            threading.Thread(
                target=self._resolve_workshop_title_async,
                args=(job_id, list(wids)),
                daemon=True,
            ).start()

    def add_resume_job(self, game_data, selected_depots, dest_path):
        """Add an interrupted omega_factor download back to the queue."""
        if threading.current_thread() is not threading.main_thread():
            payload = {
                "game_data": game_data,
                "selected_depots": list(selected_depots),
                "dest_path": dest_path,
            }
            if self.main_window and hasattr(self.main_window, "_main_thread_callable"):
                self.main_window._main_thread_callable.emit(
                    lambda p=payload: self.add_resume_job(
                        p["game_data"], p["selected_depots"], p["dest_path"]
                    )
                )
            return

        display_name = (
            game_data.get("game_name")
            or f"App {game_data.get('appid', 'Unknown')}"
        )
        job = {
            "id": uuid.uuid4().hex,
            "type": "resume_omega",
            "metadata": {"game_name": f"{display_name} (Resume)"},
            "resume_data": {
                "game_data": game_data,
                "selected_depots": list(selected_depots),
                "dest_path": dest_path,
            },
        }
        self.job_queue.append(job)
        logger.info(f"Added resume job to queue: {display_name}")
        self._update_ui_state()

        if not self.main_window.task_manager.is_processing:
            logger.info("Not processing, starting resumed omega job from queue.")
            if (
                hasattr(self.main_window, "log_output")
                and self.main_window.log_output
            ):
                self.main_window.log_output.clear()
            self._start_next_job()
        else:
            logger.info("App is busy, resume job added to queue.")

    def _resolve_workshop_title_async(
        self, job_id: str, wids: list
    ) -> None:
        """Fetch Workshop item details in a background thread without blocking the GUI."""
        try:
            import requests

            wid_first = wids[0]
            url = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
            r = requests.post(
                url,
                data={"itemcount": 1, "publishedfileids[0]": wid_first},
                timeout=4,
            )
            if r.status_code == 200:
                det = (
                    r.json()
                    .get("response", {})
                    .get("publishedfiledetails", [{}])[0]
                )
                title = det.get("title")
                consumer_appid = str(det.get("consumer_app_id", ""))
                if title:
                    QMetaObject.invokeMethod(
                        self,
                        "_on_workshop_title_resolved",
                        Qt.ConnectionType.QueuedConnection,
                        Q_ARG(str, job_id),
                        Q_ARG(str, str(title)),
                        Q_ARG(str, consumer_appid),
                        Q_ARG(int, len(wids)),
                    )
        except Exception as e:
            logger.debug(
                f"Could not resolve workshop title for queue display: {e}"
            )

    @pyqtSlot(str, str, str, int)
    def _on_workshop_title_resolved(
        self, job_id: str, title: str, consumer_appid: str, total_wids: int
    ) -> None:
        """Update queued or active Workshop job display name on the main thread."""
        parent_game_name = ""
        if self.main_window and getattr(self.main_window, "game_manager", None):
            game = self.main_window.game_manager.get_game(consumer_appid)
            if game:
                parent_game_name = game.get("game_name", "")

        if total_wids > 1:
            display_name = f"Workshop: {title} & {total_wids - 1} more"
        else:
            display_name = f"Workshop: {title}"
        if parent_game_name:
            display_name += f" ({parent_game_name})"

        # Update if still waiting in the queue
        updated_in_queue = False
        for job in self.job_queue:
            if job.get("id") == job_id:
                job["metadata"]["game_name"] = display_name
                job["workshop_data"]["display_name"] = display_name
                updated_in_queue = True
                break

        if updated_in_queue:
            self._update_queue_display()

        # Update if already popped and actively running in TaskManager
        tm = getattr(self.main_window, "task_manager", None)
        if tm and tm.is_processing and tm.workshop_task is not None:
            if (
                isinstance(tm.game_data, dict)
                and tm.game_data.get("appid") == "Workshop"
                and getattr(tm, "active_workshop_job_id", None) == job_id
            ):
                tm.current_job = display_name
                if isinstance(tm.current_job_metadata, dict):
                    tm.current_job_metadata["game_name"] = display_name
                tm.game_data["game_name"] = display_name
                st = getattr(self.main_window, "simplified_terminal", None)
                if st:
                    if hasattr(st, "dl_text_2_0") and st.dl_text_2_0:
                        st.dl_text_2_0.setText(f"Downloading {display_name}")
                    if hasattr(st, "active_game_card") and st.active_game_card:
                        if hasattr(st.active_game_card, "title_label"):
                            st.active_game_card.title_label.setText(display_name)

    def add_job(self, file_path, metadata=None):
        """Add a job to the queue (Thread-Safe)"""
        if threading.current_thread() is not threading.main_thread():
            import json as _json

            try:
                meta_str = _json.dumps(metadata or {})
            except Exception:
                meta_str = "{}"
            QMetaObject.invokeMethod(
                self,
                "_add_job_on_main_thread",
                Qt.ConnectionType.QueuedConnection,
                Q_ARG(str, file_path),
                Q_ARG(str, meta_str),
            )
            return

        self._do_add_job(file_path, metadata)

    @pyqtSlot(str, str)
    def _add_job_on_main_thread(self, file_path: str, meta_str: str) -> None:
        """Slot that runs on the main thread to safely add a job."""
        import json as _json

        try:
            metadata = _json.loads(meta_str)
        except Exception:
            metadata = {}
        self._do_add_job(file_path, metadata)

    def _do_add_job(self, file_path: str, metadata: dict) -> None:
        """Internal: actually add the job on the main thread."""
        if not os.path.exists(file_path):
            logger.error(
                f"Failed to add job: file {file_path} does not exist."
            )
            ThemedMessageBox.critical(
                self.main_window,
                "Error",
                f"Could not add job: File not found at {file_path}",
            )
            return

        job = {"path": file_path, "metadata": metadata or {}}
        self.job_queue.append(job)
        logger.info(f"Added new job to queue: {os.path.basename(file_path)}")

        self._update_ui_state()

        if not self.main_window.task_manager.is_processing:
            logger.info("Not processing, starting new job from queue.")
            if (
                hasattr(self.main_window, "log_output")
                and self.main_window.log_output
            ):
                self.main_window.log_output.clear()
            self._start_next_job()
        else:
            logger.info("App is busy, job added to queue.")

    def move_item_up(self):
        """Move selected queue item up"""
        current_row = self.main_window.ui_state.queue_list_widget.currentRow()
        if current_row > 0:
            item = self.job_queue.pop(current_row)
            self.job_queue.insert(current_row - 1, item)
            self._update_queue_display()
            self.main_window.ui_state.queue_list_widget.setCurrentRow(
                current_row - 1
            )

    def move_item_down(self):
        """Move selected queue item down"""
        current_row = self.main_window.ui_state.queue_list_widget.currentRow()
        if current_row != -1 and current_row < len(self.job_queue) - 1:
            item = self.job_queue.pop(current_row)
            self.job_queue.insert(current_row + 1, item)
            self._update_queue_display()
            self.main_window.ui_state.queue_list_widget.setCurrentRow(
                current_row + 1
            )

    def remove_item(self):
        """Remove selected queue item"""
        current_row = self.main_window.ui_state.queue_list_widget.currentRow()
        if current_row == -1:
            logger.debug("Remove item clicked, but no item is selected.")
            return

        try:
            removed_job = self.job_queue.pop(current_row)
            job_label = (
                removed_job.get("path")
                or removed_job.get("metadata", {}).get("game_name")
                or removed_job.get("workshop_data", {}).get("display_name", "Workshop Job")
            )
            logger.info(
                f"Removed job from queue: {os.path.basename(str(job_label))}"
            )
            self._update_queue_display()

            if (
                current_row
                < self.main_window.ui_state.queue_list_widget.count()
            ):
                self.main_window.ui_state.queue_list_widget.setCurrentRow(
                    current_row
                )
            elif self.main_window.ui_state.queue_list_widget.count() > 0:
                self.main_window.ui_state.queue_list_widget.setCurrentRow(
                    current_row - 1
                )

        except Exception as e:
            logger.error(f"Error removing queue item: {e}", exc_info=True)

    def _start_next_job(self):
        """Start the next job in queue"""
        self._update_ui_state()

        if not self.job_queue:
            self._handle_queue_completion()
            return

        next_job = self.job_queue.pop(0)
        self._update_ui_state()

        if next_job.get("type") == "workshop":
            workshop_data = next_job["workshop_data"]
            self.main_window.task_manager.start_workshop_download(
                workshop_data
            )
        elif next_job.get("type") == "resume_omega":
            rd = next_job["resume_data"]
            self.main_window.task_manager.start_omega_resume(
                rd["game_data"], rd["selected_depots"], rd["dest_path"]
            )
        else:
            file_path = next_job["path"]
            metadata = next_job.get("metadata", {})
            self.main_window.task_manager.start_zip_processing(
                file_path, metadata
            )

    def _handle_queue_completion(self):
        """Handle when queue is empty"""
        if self.is_showing_completion_dialog:
            return

        self.is_showing_completion_dialog = True
        try:
            was_pending = self.steam_restart_prompt_pending
            self.steam_restart_prompt_pending = False

            if was_pending:
                from utils.settings import get_settings

                settings = get_settings()
                prompt_steam_restart = settings.value(
                    "prompt_steam_restart", True, type=bool
                )

                if prompt_steam_restart:
                    QTimer.singleShot(
                        0,
                        lambda count=self.jobs_completed_count: self._prompt_for_steam_restart(
                            count
                        ),
                    )
                else:
                    logger.info(
                        "Steam restart prompt disabled by settings. Skipping prompt."
                    )
            elif self.jobs_completed_count > 0:
                logger.info(
                    f"Queue Finished: All {self.jobs_completed_count} job(s) have finished successfully!"
                )

            from utils.settings import get_settings
            should_rescan = get_settings().value("rescan_library_after_download", True, type=bool)

            if (
                should_rescan
                and hasattr(self.main_window, "game_manager")
                and self.main_window.game_manager
            ):
                logger.info(
                    "[JobQueue] Queue completed: Triggering consolidated library scan."
                )
                self.main_window.game_manager.scan_steam_libraries_async()
            else:
                logger.info(
                    f"[JobQueue] Queue completed: Skipping library scan (rescan_enabled={should_rescan})."
                )

            self.jobs_completed_count = 0
        finally:
            self.is_showing_completion_dialog = False

    def _update_ui_state(self):
        """Update UI based on queue state"""
        if not self.main_window or not self.main_window.isVisible():
            return

        has_jobs = len(self.job_queue) > 0
        is_processing = self.main_window.task_manager.is_processing

        self.main_window.ui_state.update_queue_visibility(
            is_processing, has_jobs
        )
        self._update_queue_display()

    @staticmethod
    def _queue_action_label(job):
        """Truthful right-aligned action word for one waiting job."""
        if job.get("type") == "workshop":
            return "Workshop"
        if job.get("type") == "resume_omega":
            return "Resume"
        metadata = job.get("metadata") or {}
        action_words = {
            "verify": "Verify",
            "validating": "Verify",
            "update": "Update",
            "install": "Install",
            "download": "Download",
        }
        for key in ("action", "job_type", "type"):
            word = action_words.get(str(metadata.get(key) or "").strip().lower())
            if word:
                return word
        return "Download"

    @staticmethod
    def _queue_appid(job):
        """Numeric game AppID for one waiting job, or ``None``."""
        from ui.widgets.downloads_surface import numeric_appid

        candidates = []
        metadata = job.get("metadata") or {}
        candidates.extend([metadata.get("appid"), metadata.get("app_id")])
        resume_data = job.get("resume_data") or {}
        resume_game = resume_data.get("game_data") or {}
        candidates.extend([resume_game.get("appid"), resume_game.get("app_id")])
        workshop_data = job.get("workshop_data") or {}
        candidates.extend(
            [workshop_data.get("consumer_appid"), workshop_data.get("appid")]
        )
        path = job.get("path") or ""
        filename = os.path.basename(str(path))
        if filename.startswith("accela_fetch_") and filename.endswith(".zip"):
            candidates.append(filename[13:-4])
        for candidate in candidates:
            appid = numeric_appid(candidate)
            if appid:
                return appid
        return None

    def _update_queue_display(self):
        """Update the queue list widget (and any live Downloads surface)."""
        queue_list_widget = getattr(
            getattr(self.main_window, "ui_state", None), "queue_list_widget", None
        )
        if queue_list_widget is not None:
            queue_list_widget.clear()
        display_names = []
        for job in self.job_queue:
            if job.get("type") == "workshop":
                game_name = job.get("workshop_data", {}).get("display_name")
                if not game_name:
                    wids_count = len(job["workshop_data"]["wids"])
                    game_name = f"Workshop Downloader ({wids_count} items)"
            else:
                game_name = job.get("metadata", {}).get("game_name")
                if not game_name:
                    filename = os.path.basename(job["path"])
                    if filename.startswith(
                        "accela_fetch_"
                    ) and filename.endswith(".zip"):
                        appid = filename[13:-4]
                        if self.main_window.game_manager:
                            game = self.main_window.game_manager.get_game(
                                appid
                            )
                            if game:
                                game_name = game.get("game_name")
                if not game_name:
                    game_name = os.path.basename(job["path"])
            display_names.append(game_name)
        if queue_list_widget is not None:
            queue_list_widget.addItems(display_names)

        # Additive sync for the inline Downloads surface/footer. The
        # original list above (and its row indices, which reorder/remove
        # use) is untouched; rows keep waiting-queue order, with the
        # action word and a numeric AppID (or None) per job.
        sync_downloads = getattr(self.main_window, "_sync_downloads_queue", None)
        if callable(sync_downloads):
            rows = [
                (str(name), self._queue_action_label(job), self._queue_appid(job))
                for job, name in zip(self.job_queue, display_names)
            ]
            try:
                sync_downloads(rows)
            except Exception as e:
                logger.debug(f"[Downloads] Queue sync skipped: {e}")

    def _check_if_safe_to_start_next_job(self):
        """Check if it's safe to start the next job"""
        if (
            not self.main_window.task_manager.is_processing
            and not self.main_window.task_manager.is_awaiting_zip_task_stop
            and not self.main_window.task_manager.is_awaiting_speed_monitor_stop
            and not self.main_window.task_manager.is_awaiting_download_stop
            and not getattr(
                self.main_window.task_manager,
                "is_awaiting_workshop_stop",
                False,
            )
            and not self.main_window.task_manager.achievement_task_runner
        ):
            logger.debug(
                "All thread cleanup flags are clear. Safe to start next job."
            )
            self._start_next_job()
        else:
            logger.debug(
                f"Not starting next job yet. State: "
                f"is_processing={self.main_window.task_manager.is_processing}, "
                f"awaiting_zip={self.main_window.task_manager.is_awaiting_zip_task_stop}, "
                f"awaiting_speed={self.main_window.task_manager.is_awaiting_speed_monitor_stop}, "
                f"awaiting_download={self.main_window.task_manager.is_awaiting_download_stop}, "
                f"achievement_runner={self.main_window.task_manager.achievement_task_runner is not None}"
            )

    def check_if_safe_to_start_next_job(self):
        self._check_if_safe_to_start_next_job()

    def _prompt_for_steam_restart(self, completed_count=0):
        """Informative log on queue completion. Steam restart is no longer used."""
        logger.info(
            f"All {completed_count} job(s) finished successfully. "
            "SLSsteam and Steam discover games dynamically without restarting."
        )

    def clear(self):
        """Clear the job queue"""
        self.job_queue.clear()
        self._update_ui_state()