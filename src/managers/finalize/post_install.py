"""Post-download finalisation phase (ACF, depotcache, integration files).

Extracted from ``managers/task_manager.py``. Composed back into TaskManager via
``PostInstallMixin`` so the public API is unchanged.
"""

import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import json
import urllib.request
import urllib.error
from pathlib import Path
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QTimer, QMetaObject, Qt, pyqtSlot, pyqtSignal
from PyQt6.QtWidgets import QFileDialog

from core import steam_helpers
from utils.activity import COMPONENT, CONFIG, log_step
from utils.helpers import get_base_path
from utils.paths import Paths
from utils.steam_manifest import get_game_directory, write_acf_file
from utils.wrapper_metadata import persist_selected_dlcs
from utils.yaml_config_manager import (
    get_user_config_path,
    add_additional_app,
    add_dlc_data,
    is_slssteam_mode_enabled,
    is_slssteam_config_management_enabled,
)

logger = logging.getLogger(__name__)


class PostInstallMixin:
    """Runs the finalisation phase once a download has completed."""

    def _on_download_complete(self):
        """Handle download completion"""
        # A stopped task also emits ``completed`` (its terminal "ended" signal);
        # never finalise an install whose downloader was told to stop.
        stopped = (
            self.download_task is not None
            and getattr(self.download_task, "is_running_flag", True) is False
        )
        if self.is_cancelling or stopped:
            if self._delete_files_on_cancel:
                self._cleanup_cancelled_job_files()
            self.job_finished()
            return

        self._stop_speed_monitor()
        self.main_window.progress_bar.setValue(100)

        # Record download completion time and metrics
        self._download_end_time = time.time()
        duration = self._download_end_time - self._download_start_time
        if duration <= 0:
            duration = 0.1

        total_size = 0
        actual_size = 0
        actual_uncompressed = 0
        if self.download_task:
            total_size = getattr(self.download_task, "total_download_size_for_this_job", 0)
            actual_size = getattr(self.download_task, "actual_download_bytes_for_this_job", 0)
            actual_uncompressed = getattr(self.download_task, "actual_uncompressed_bytes_for_this_job", 0)

        effective_download_size = actual_size if actual_size > 0 else total_size
        self._last_download_duration = duration
        self._last_download_size = effective_download_size
        self._last_total_size = total_size
        self._last_uncompressed_size = actual_uncompressed
        self._last_download_avg_speed = effective_download_size / duration

        if self.main_window and hasattr(self.main_window, "simplified_terminal") and self.main_window.simplified_terminal:
            self.main_window.simplified_terminal.set_stage_status("download", "completed")

        if not self.game_data:
            if self.is_processing:
                self.job_finished()
            return

        unkeyed_depots = getattr(self.download_task, "unkeyed_depots", None)
        if unkeyed_depots:
            from ui.dialogs.themed_message_box import ThemedMessageBox
            ThemedMessageBox.warning(
                self.main_window,
                "AT0-M Depots Excluded",
                "Steam will install the remaining keyed depots, but these selected "
                "depots had no decryption key and were excluded:\n\n"
                + ", ".join(str(d) for d in unkeyed_depots),
            )

        self.main_window.drop_text_label.setText("Finalizing installation...")
        logger.info("Starting post-download I/O processing in background thread...")

        size_on_disk = 0
        if self.download_task:
            size_on_disk = self.download_task.total_download_size_for_this_job

        # Capture settings
        auto_apply_goldberg_val = self.settings.value(
            "auto_apply_goldberg", False, type=bool
        )
        config_management_enabled_val = False
        try:
            config_management_enabled_val = is_slssteam_config_management_enabled()
        except OSError as e:
            logger.error(f"Error checking config management status: {e}")

        # Signal the finalize thread to abort if it's still running
        self._finalize_cancel_event.clear()
        self._finalize_error = None
        # Fresh transaction state for this job BEFORE the worker starts, so
        # no stale outcome from a previous job can be mistaken for this
        # job's required-write result by the queued completion slot.
        self._finalize_tx_done = False
        self._finalize_tx_outcome = None
        self._finalize_worker_active = True
        self._omega_ack_required = False
        self._omega_ack_ok = True
        self._omega_cleanup_ok = True
        self._omega_consume_error = None
        # Start the worker thread
        threading.Thread(
            target=self._run_finalize_io_worker,
            args=(size_on_disk, auto_apply_goldberg_val, config_management_enabled_val),
            daemon=True,
            name="FinalizeIOWorker",
        ).start()

    def _reconcile_install_size(self, fallback_size: int) -> int:
        """Measure actual game bytes on disk without walking the library root."""
        try:
            dest_path = getattr(self, "current_dest_path", None)
            if not dest_path:
                return fallback_size
            from utils.steam_acf import _measure_install_size

            game_data = dict(self.game_data or {})
            resolved_dir = get_game_directory(dest_path, game_data)
            if resolved_dir:
                game_data["install_path"] = resolved_dir
            measured = _measure_install_size(game_data)
            if measured > 0:
                return measured
        except Exception as _meas_err:
            logger.debug(f"[PostInstall] Size reconciliation skipped: {_meas_err}")
        return fallback_size

    def _run_finalize_io_worker(
        self, size_on_disk: int, auto_apply_goldberg: bool, config_enabled: bool
    ):
        """Background thread worker for post-download I/O.

        Checks _finalize_cancel_event at each major step so the thread can exit
        cleanly when the user cancels before finalization completes.

        This worker owns the whole required-write transaction: it acquires
        the omega lease once, runs the phase-1 steps and then the required
        DB-upsert / registration / ack transaction
        (``_run_required_finalize_transaction``) on this same thread under
        that one lease hold, records the outcome, and only then releases
        the lease and queues ``_finalize_job_logic`` on the Qt thread for
        optional steps + success publication.
        """
        self._finalize_worker_active = True
        try:
            if self._finalize_cancel_event.is_set() or self.is_cancelling:
                self._store_finalize_tx_outcome(ok=False, cancelled=True)
                return
            # Hold the omega install lease across ALL required finalize
            # writes on this thread (phase-1 steps + DB/registration/ack
            # transaction, released in this worker's finally): no new
            # attempt can replace the spec/intent underneath this finalizer.
            if not self._ensure_omega_finalize_lease():
                raise RuntimeError(
                    getattr(self, "_finalize_error", None)
                    or "omega finalize lease/binding check failed"
                )
            # Reconcile with bytes actually on disk on the worker thread: delta
            # downloads, skipped chunk retries and partial clears make the
            # download proxy overstate. Fall back to the proxy when unavailable.
            size_on_disk = self._reconcile_install_size(size_on_disk)
            if self._finalize_cancel_event.is_set() or self.is_cancelling:
                return
            # Bracket the whole phase so the log reads as a narrative and the
            # status pager shows what is happening instead of going stale while
            # several slow I/O steps run back to back.
            #
            # The steps run in a fixed order and each checks for cancellation.
            # A `return` inside the `with` would run the context manager's
            # success path and log "done" for a cancelled job, so the loop
            # breaks out instead and the outcome is recorded explicitly.
            from utils.game_modes import is_standalone_game
            is_standalone = is_standalone_game(
                {
                    **(self.game_data or {}),
                    "install_path": self.current_dest_path,
                }
                if self.current_dest_path
                else self.game_data
            )
            if is_standalone and self.game_data:
                self.game_data["is_standalone"] = True
                self.game_data["source"] = "Standalone"

            cancelled = False
            with log_step(
                "Finalizing install",
                category=CONFIG,
                skipped_message="cancelled",
            ) as step:
                if is_standalone:
                    steps = (
                        ("standalone record", lambda: self._finalize_standalone_record(size_on_disk)),
                        ("permissions", self._set_linux_binary_permissions),
                        ("emulation", lambda: self._finalize_goldberg(auto_apply_goldberg)),
                    )
                else:
                    steps = (
                        ("manifests", lambda: self._finalize_acf_and_manifests(size_on_disk)),
                        ("wrapper metadata", self._persist_wrapper_metadata),
                        ("platform specifics", lambda: self._finalize_platform_specifics(config_enabled)),
                        ("emulation", lambda: self._finalize_goldberg(auto_apply_goldberg)),
                        ("eosproxy", self._finalize_eosproxy),
                        ("greenluma", lambda: self._finalize_greenluma(config_enabled)),
                    )
                for name, run_step in steps:
                    if self._finalize_cancel_event.is_set() or self.is_cancelling:
                        cancelled = True
                        break
                    logger.debug("Finalize step: %s", name)
                    try:
                        run_step()
                    except Exception as e:
                        # A failed step must not be reported as a successful
                        # install. Stop the chain and let _finalize_job_logic
                        # mark the job failed without applying up_to_date.
                        self._finalize_error = f"{name}: {e}"
                        logger.error(
                            f"Finalize step '{name}' failed: {e}", exc_info=True
                        )
                        break

                # Required-write transaction, still on this worker thread
                # under the lease acquired above: DB upsert, AT0-M
                # registration and the durable omega ack. It runs only when
                # every phase-1 step succeeded; otherwise the outcome is
                # recorded as failed/cancelled without any further writes.
                if cancelled or self._finalize_cancel_event.is_set() or self.is_cancelling:
                    cancelled = True
                    self._store_finalize_tx_outcome(ok=False, cancelled=True)
                elif self._finalize_error:
                    self._store_finalize_tx_outcome(
                        ok=False, error=str(self._finalize_error)
                    )
                else:
                    self._run_required_finalize_transaction()

                if cancelled:
                    step["result"] = "cancelled"
                elif self._finalize_error:
                    step["result"] = "failed"
                else:
                    step["result"] = "complete"

        except Exception as e:
            self._finalize_error = str(e)
            logger.error(
                f"Critical error in post-processing thread: {e}", exc_info=True
            )
        finally:
            self._finalize_worker_active = False
            if not getattr(self, "_finalize_tx_done", False):
                _cancelled = bool(
                    getattr(self, "_finalize_cancel_event", None) is not None
                    and self._finalize_cancel_event.is_set()
                ) or bool(getattr(self, "is_cancelling", False))
                self._store_finalize_tx_outcome(
                    ok=False,
                    cancelled=_cancelled,
                    error=None if _cancelled else getattr(self, "_finalize_error", None),
                )
            # Release this thread's lease (held across phase-1 steps AND
            # the required transaction) before the queued main-thread
            # finish, which only consumes the recorded outcome.
            _release = getattr(self, "_release_omega_finalize_lease", None)
            if callable(_release):
                _release()
            # Always invoke _finalize_job_logic so cancel during finalize still
            # calls job_finished() and clears is_processing instead of deadlocking.
            QMetaObject.invokeMethod(
                self, "_finalize_job_logic", Qt.ConnectionType.QueuedConnection
            )

    def _finalize_standalone_record(self, size_on_disk: int):
        """Register a standalone custom-folder installation in DatabaseManager."""
        try:
            if not self.game_data or not self.current_dest_path:
                return
            from managers.db_manager import DatabaseManager
            from utils.steam_manifest import get_game_directory

            appid = str(self.game_data.get("appid", ""))
            game_name = str(self.game_data.get("name") or self.game_data.get("game_name") or f"App {appid}")
            buildid = str(self.game_data.get("buildid", ""))
            game_dir = get_game_directory(self.current_dest_path, self.game_data)
            DatabaseManager().save_standalone_game(
                appid=appid,
                game_name=game_name,
                install_path=game_dir,
                buildid=buildid,
                size=size_on_disk,
                strict=True,
            )
            logger.info(f"[PostInstall] Saved standalone game '{game_name}' ({appid}) at {game_dir}")
            # NOTE: the pending-finalization marker is deliberately NOT
            # consumed here. The consume boundary is the required-write
            # transaction success (after the DB upsert in the same worker
            # finalize), so a late registration failure stays retryable
            # as finalization-only.
        except Exception:
            # Fail like the ACF step: the finalize worker records
            # _finalize_error so the job is not marked up-to-date.
            raise

    def _omega_proxy_gate_pending(self) -> bool:
        """True while a resumed proxied job still needs its transport decision.

        Durable fields only: the transient ``_omega_proxy_gate_pending``
        flag is cleared by the download task the moment the user decides,
        and that must not ungate anything by itself — the saved job's
        proxy requirement (``_omega_resume_proxy_required`` or the intent)
        is what keeps the gate pending until the attempt completes.
        """
        gd = getattr(self, "game_data", None) or {}
        if not gd.get("from_omega_resume"):
            return False
        if gd.get("_omega_resume_proxy_required"):
            return True
        intent = gd.get("_omega_install_intent")
        return bool(isinstance(intent, dict) and intent.get("proxy_required"))

    def _achievements_allowed_for_job(self) -> bool:
        """Optional network side-work (SLScheevo Store/Community) gate.

        Recovery jobs never start achievement generation: a proxied
        resume must not leak Store/Community traffic before the user's
        transport decision, and a local-only finalization has no
        authorized route at all. Skipping for all omega recoveries is
        the safe default — achievements are optional cosmetics.
        """
        gd = getattr(self, "game_data", None) or {}
        if gd.get("from_omega_resume"):
            return False
        gate = getattr(self, "_omega_proxy_gate_pending", None)
        if callable(gate) and gate():
            return False
        return True

    def _store_finalize_tx_outcome(self, *, ok, cancelled=False, error=None,
                                   appid="", is_stale=False):
        """Record the required-write transaction outcome for the Qt slot."""
        outcome = {
            "ok": bool(ok),
            "cancelled": bool(cancelled),
            "error": str(error) if error else None,
            "appid": str(appid or ""),
            "is_stale": bool(is_stale),
        }
        self._finalize_tx_outcome = outcome
        self._finalize_tx_done = True
        return outcome

    def _omega_binding_required(self) -> bool:
        """True when this job carries an omega attempt binding to verify."""
        gd = getattr(self, "game_data", None) or {}
        return bool(
            gd.get("from_omega_resume")
            or gd.get("_omega_install_intent")
            or gd.get("_omega_worker_job_id")
            or gd.get("_omega_resume_job_id")
            or gd.get("_omega_output_dir")
            or gd.get("_omega_resume_output_dir")
            or gd.get("_omega_finalization_only")
        )

    def _ensure_omega_finalize_lease(self) -> bool:
        """Hold the install lease across finalization; verify attempt binding.

        Acquired once by the thread running the required-write
        transaction (the finalize worker) and released by that same
        thread after the ack. While held, no new worker attempt can
        replace the spec/intent mid-finalize, and the consume-time
        recheck inside clear_finalization_state runs under the same
        transaction. Fails CLOSED for every omega-bound job: a missing
        ``.omega`` dir/spec, a busy lease, an unavailable lease module
        or any binding mismatch marks the finalize failed before any
        write (marker retained for the owning attempt's retry).
        """
        if getattr(self, "_omega_finalize_lease_cm", None) is not None:
            owner = getattr(self, "_omega_finalize_lease_owner", None)
            if owner is not None and owner != threading.get_ident():
                self._finalize_error = (
                    "omega finalize lease is held by another thread; "
                    "refusing cross-thread finalize against its binding"
                )
                logger.error(f"[PostInstall] {self._finalize_error}")
                return False
            return True
        gd = getattr(self, "game_data", None) or {}
        if not self._omega_binding_required():
            return True
        try:
            from core.omega_resume import (
                finalization_ack_matches,
                install_lease,
                intent_fingerprint,
                load_durable_finalization_ack,
                load_job_spec_file,
                sanitize_install_intent,
            )
        except Exception as err:
            self._finalize_error = f"omega finalize lease unavailable: {err}"
            logger.error(f"[PostInstall] {self._finalize_error}")
            return False
        chosen = None
        for cand in self._omega_output_candidates():
            if (Path(cand) / ".omega").is_dir():
                chosen = cand
                break
        if chosen is None:
            self._finalize_error = (
                "finalize binding missing: no .omega state directory "
                "for this omega job"
            )
            logger.error(f"[PostInstall] {self._finalize_error}")
            return False
        cm = install_lease(chosen)
        try:
            acquired = cm.__enter__()
        except Exception as err:
            self._finalize_error = f"omega finalize lease enter failed: {err}"
            logger.error(f"[PostInstall] {self._finalize_error}")
            return False
        if not acquired:
            self._finalize_error = (
                "omega install lease is held by another attempt; "
                "refusing to finalize against a changing attempt binding"
            )
            return False
        self._omega_finalize_lease_cm = cm
        self._omega_finalize_lease_owner = threading.get_ident()
        # Exact leased destination: consume (ack + cleanup) may touch
        # only this directory, never other omega candidates.
        self._omega_finalize_lease_dir = os.path.normpath(os.path.realpath(str(chosen)))
        # Binding verification inside the lease: the payload's CURRENT
        # worker (from job_started, or the proven saved worker for
        # finalization-only) and intent must match the saved spec exactly.
        # Missing/mismatched binding fails finalization before any write.
        try:
            spec = load_job_spec_file(chosen)
            if spec is None:
                raise RuntimeError(
                    "finalize binding missing: saved omega spec unavailable under lease"
                )
            spec_job = str(spec["job_id"]) if spec.get("job_id") is not None else None
            embedded = sanitize_install_intent(spec.get("install_intent"))
            intent = sanitize_install_intent(gd.get("_omega_install_intent"))
            current_worker = gd.get("_omega_worker_job_id") or (
                spec_job if gd.get("_omega_finalization_only") else None
            )
            if not current_worker:
                raise RuntimeError(
                    "finalize binding missing: no current worker job id in payload"
                )
            if not spec_job or str(current_worker) != spec_job:
                raise RuntimeError(
                    f"finalize binding changed: current worker '{current_worker}' != saved spec job '{spec_job}'"
                )
            _spec_req = spec.get("request") if isinstance(spec.get("request"), dict) else {}
            _spec_appid = _spec_req.get("app_id") if _spec_req else None
            if _spec_appid is not None and gd.get("appid") and str(_spec_appid) != str(gd.get("appid")):
                raise RuntimeError(
                    "finalize binding changed: saved spec appid does not match payload appid"
                )
            if embedded is not None:
                if embedded.get("worker_job_id") and str(embedded["worker_job_id"]) != spec_job:
                    raise RuntimeError(
                        "finalize binding changed: embedded intent worker does not match saved spec job"
                    )
                if intent is None:
                    raise RuntimeError(
                        "finalize binding missing: payload lacks the bound install intent"
                    )
                if intent_fingerprint(intent) != intent_fingerprint(embedded):
                    raise RuntimeError(
                        "finalize binding changed: in-memory intent no longer matches saved spec intent"
                    )
            elif intent is not None:
                raise RuntimeError(
                    "finalize binding changed: payload intent is not bound in the saved spec"
                )
            # Already-finalized repeat check UNDER the held lease, before
            # any write: a queued retry racing another finalizer that
            # already acked this exact attempt (modern worker+intent, or
            # legacy worker+NULL intent) must refuse with zero IO beyond
            # this lease acquisition. Only a directory-durable ack counts.
            _existing_ack = load_durable_finalization_ack(chosen)
            if finalization_ack_matches(
                _existing_ack,
                spec_job,
                embedded.get("intent_id") if embedded is not None else None,
            ):
                raise RuntimeError(
                    "this attempt was already finalized (finalization ack on disk)"
                )
        except Exception as err:
            self._finalize_error = str(err)
            logger.error(f"[PostInstall] {err}")
            self._release_omega_finalize_lease()
            return False
        return True

    def _release_omega_finalize_lease(self):
        cm = getattr(self, "_omega_finalize_lease_cm", None)
        if cm is None:
            self._omega_finalize_lease_owner = None
            self._omega_finalize_lease_dir = None
            return
        owner = getattr(self, "_omega_finalize_lease_owner", None)
        if owner is not None and owner != threading.get_ident():
            # The lease registry is owner-thread reentrant: releasing
            # another thread's hold would corrupt its depth accounting
            # and silently unlock the running worker's transaction.
            logger.warning(
                "[PostInstall] Omega lease release from non-owner thread ignored"
            )
            return
        self._omega_finalize_lease_cm = None
        self._omega_finalize_lease_owner = None
        self._omega_finalize_lease_dir = None
        try:
            cm.__exit__(None, None, None)
        except Exception as err:
            logger.debug(f"[PostInstall] Omega lease release failed: {err}")

    def _omega_output_candidates(self):
        """Candidate install dirs that may hold this job's ``.omega`` state."""
        gd = self.game_data or {}
        candidates = []
        for cand in (gd.get("_omega_output_dir"), gd.get("_omega_resume_output_dir")):
            if cand:
                candidates.append(str(cand))
        try:
            game_dir = get_game_directory(getattr(self, "current_dest_path", "") or "", gd)
            if game_dir:
                candidates.append(str(game_dir))
        except Exception as dir_err:
            logger.debug(f"[PostInstall] Could not resolve game dir for omega state: {dir_err}")
        if getattr(self, "current_dest_path", None):
            candidates.append(str(self.current_dest_path))
        return list(dict.fromkeys(candidates))

    def _consume_omega_finalization_state(self) -> bool:
        """Ack this attempt durably, then optionally clear its sidecars.

        Returns the REQUIRED ack result: ``True`` when no ack is required
        for this job/candidate or the durable attempt-bound ack was
        written; ``False`` when a required ack was refused (or raised).
        Callers must treat ``False`` as a failed finalization: recovery
        state is retained and no success may be published. Sidecar
        cleanup (marker/intent unlink) is separate and OPTIONAL — once
        the ack is durable, discovery suppresses this exact attempt via
        the ack even if cleanup fails; the cleanup outcome is recorded
        on ``_omega_cleanup_ok`` and never changes the return value.

        Runs on the transaction thread INSIDE the held finalize lease
        (reentrant): ``write_finalization_ack`` verifies the exact spec
        binding + journal completions, never a subprocess release.
        Clearing stays bound to the owning attempt (intent fingerprint
        + worker job) when the marker carries that binding.
        """
        gd = self.game_data or {}
        self._omega_ack_required = False
        self._omega_ack_ok = True
        self._omega_cleanup_ok = True
        self._omega_consume_error = None
        # Duck-typed so unbound calls on plain test doubles still work.
        _binding_fn = getattr(self, "_omega_binding_required", None)
        if callable(_binding_fn):
            binding_required = bool(_binding_fn())
        else:
            binding_required = bool(
                gd.get("from_omega_resume")
                or gd.get("_omega_install_intent")
                or gd.get("_omega_worker_job_id")
                or gd.get("_omega_resume_job_id")
                or gd.get("_omega_output_dir")
                or gd.get("_omega_resume_output_dir")
                or gd.get("_omega_finalization_only")
            )
        if not binding_required:
            # Normal (non-omega) finalizer: return immediately. Scanning
            # candidate dirs here previously cleared a bound omega
            # attempt's pending marker/intent with no ack at all (e.g. a
            # Steam-library completion for the same game), destroying
            # its recovery state. Non-omega jobs own no omega sidecars.
            return True
        try:
            from core.omega_resume import (
                clear_finalization_state,
                intent_fingerprint,
                load_job_spec_file,
                load_pending_finalization,
                sanitize_install_intent,
                write_finalization_ack,
            )
        except Exception as clear_err:
            self._omega_consume_error = str(clear_err)
            logger.debug(f"[PostInstall] Finalization-state consume unavailable: {clear_err}")
            if binding_required:
                self._omega_ack_required = True
                self._omega_ack_ok = False
                return False
            return True
        intent = gd.get("_omega_install_intent") if isinstance(gd.get("_omega_install_intent"), dict) else None
        clean_intent = sanitize_install_intent(intent) if intent else None
        expected_fp = intent_fingerprint(clean_intent) if clean_intent else None
        expected_worker = (
            gd.get("_omega_worker_job_id")
            or gd.get("_omega_resume_job_id")
            or (intent or {}).get("worker_job_id")
        )
        ack_required_any = False
        ack_ok_all = True
        cleanup_ok = True
        # Ack AND cleanup apply only to the exact leased destination
        # under the current binding. Other candidate dirs (aliases or a
        # different job's omega state) are never touched. When no lease
        # dir is recorded (direct unbound calls), fall back to the
        # candidate scan with the same bound expectations below.
        _lease_dir = getattr(self, "_omega_finalize_lease_dir", None)
        _lease_key = (
            os.path.normpath(os.path.realpath(str(_lease_dir))) if _lease_dir else None
        )
        seen_candidates = set()
        for cand in self._omega_output_candidates():
            if not cand:
                continue
            cand_key = os.path.normpath(os.path.realpath(str(cand)))
            if cand_key in seen_candidates:
                continue
            seen_candidates.add(cand_key)
            if _lease_key is not None and cand_key != _lease_key:
                continue
            if not (Path(cand) / ".omega").is_dir():
                continue
            # Legacy markers carry no binding: consume unconditionally.
            # Bound markers: only the owning attempt may clear them.
            cand_fp, cand_worker = expected_fp, expected_worker
            try:
                marker = load_pending_finalization(cand)
            except Exception:
                marker = None
            if marker is None:
                # No marker (its write failed, or a legacy job): keep the
                # CURRENT binding expectations (expected_fp/expected_worker
                # from the payload). Never clear unconditionally -- a
                # competing attempt's loose intent must survive; the
                # ack above (when required) is what suppresses rediscovery
                # of this attempt, and clear_finalization_state itself
                # refuses a bound consume with no pending marker.
                pass
            else:
                if marker.get("worker_job_id") is None:
                    cand_worker = None
                if not marker.get("intent_fingerprint") and not marker.get("install_intent"):
                    cand_fp = None
            try:
                spec = load_job_spec_file(cand)
            except Exception:
                spec = None
            spec_job = str(spec["job_id"]) if spec and spec.get("job_id") is not None else None
            # Durable attempt-bound ack BEFORE clearing sidecars: once
            # acked, discovery suppresses this exact attempt forever via
            # the ack even though spec+journal still prove completion.
            # An ack is REQUIRED for an omega-bound job whose candidate
            # carries the saved spec; a refusal retains this candidate's
            # recovery state (no clear) and fails the whole consume.
            if binding_required and spec is not None:
                ack_required_any = True
                ack_intent_id = (clean_intent or {}).get("intent_id") or (marker or {}).get("intent_id")
                ack_worker = (
                    cand_worker
                    or expected_worker
                    or (spec_job if gd.get("_omega_finalization_only") else None)
                )
                if not ack_worker:
                    self._omega_consume_error = (
                        "omega finalization ack refused: no current worker job id"
                    )
                    logger.error(
                        "[PostInstall] Finalization ack refused for %s "
                        "(no current worker job id); retaining recovery state",
                        cand,
                    )
                    ack_ok_all = False
                    continue
                try:
                    # Legacy attempts ack by exact job id with no intent.
                    ack_written = write_finalization_ack(
                        cand,
                        str(ack_intent_id) if ack_intent_id else None,
                        str(ack_worker),
                    )
                except Exception as ack_err:
                    ack_written = False
                    self._omega_consume_error = str(ack_err)
                    logger.error(
                        "[PostInstall] Finalization ack failed for %s: %s; "
                        "retaining recovery state",
                        cand, ack_err, exc_info=True,
                    )
                if not ack_written:
                    if self._omega_consume_error is None:
                        self._omega_consume_error = (
                            "omega finalization ack refused by spec/journal binding"
                        )
                    logger.error(
                        "[PostInstall] Finalization ack refused for %s; retaining recovery state",
                        cand,
                    )
                    ack_ok_all = False
                    continue
            try:
                cleared_cand = clear_finalization_state(
                    cand,
                    expected_intent_fingerprint=cand_fp or None,
                    expected_worker_job_id=str(cand_worker) if cand_worker else None,
                )
            except Exception as clear_err:
                logger.debug(f"[PostInstall] Finalization-state consume skipped for {cand}: {clear_err}")
                cleared_cand = False
            if not cleared_cand:
                # Optional cleanup only: the durable ack (when required)
                # already governs recovery suppression.
                cleanup_ok = False
                logger.debug(
                    "[PostInstall] Finalization sidecar cleanup did not clear %s "
                    "(durable ack governs recovery suppression)",
                    cand,
                )
        self._omega_ack_required = ack_required_any
        self._omega_ack_ok = ack_ok_all
        self._omega_cleanup_ok = cleanup_ok
        return ack_ok_all

    def _clear_pending_omega_finalization(self):
        """Legacy alias: consume omega finalization state for this job."""
        return self._consume_omega_finalization_state()

    def _trusted_prior_owned_dlc_ids(self):
        """Trusted prior DLC ownership for an exact-scope sync.

        Sources are records of the *previous* selection only: the
        plugin-library record for this parent and wrapper metadata
        persisted in the install dir by an earlier finalization. The
        current intent's selection is never passed as prior ownership.
        Returns the owned ids, or ``None`` when no trusted record
        exists (the helper then uses its own DlcData/plugin reads).
        """
        gd = self.game_data or {}
        appid = str(gd.get("appid") or "")
        owned: List[str] = []
        seen = set()
        found = False

        def _add(values):
            for v in values or []:
                text = str(v).strip()
                if text.isdigit() and text != appid and text not in seen:
                    seen.add(text)
                    owned.append(text)

        try:
            from utils.plugin_games import load_plugin_library

            rec = (load_plugin_library() or {}).get(appid, {})
            if isinstance(rec, dict) and rec:
                found = True
                _add(rec.get("dlc_appids") or [])
        except Exception as e:
            logger.debug(f"[PostInstall] Prior plugin ownership record unreadable: {e}")
        try:
            from utils.wrapper_metadata import load_selected_dlcs

            game_dir = get_game_directory(
                getattr(self, "current_dest_path", "") or "", gd
            )
            if game_dir:
                meta_file = (
                    Path(game_dir) / ".DepotDownloader" / "accela_wrapper_metadata.json"
                )
                if meta_file.is_file():
                    found = True
                    _add(load_selected_dlcs(game_dir))
        except Exception as e:
            logger.debug(f"[PostInstall] Wrapper ownership record unreadable: {e}")
        return owned if found else None

    def _ensure_omega_recovery_depot_keys(self, desired_ids=None, *, required=True):
        """Supply fingerprint-matched keys for the full desired scope.

        Recovery payloads are sparse: ``game_data["depots"]`` often only
        covers the executed resume subset (or is empty), while the
        exact-scope DLC sync and AT0-M registration need a validated
        key for every desired depot. Sources, in order: depot metadata
        / ``depot_keys`` in the payload, the full-scope
        ``_resume_keys`` (``job.resume_matched_keys`` forwarded by
        build_resume_game_data -- never the execution subset), then a
        local DepotKeyManager / prior-plugin-record lookup. No network.
        When the saved spec (read here under the held lease) carries
        key fingerprints, candidates are SHA-1 rechecked against them
        and the fingerprints are forwarded as
        ``gd["_resume_key_fingerprints"]`` for the DLC helper's own
        recheck. A desired depot with no matched key (other than a
        shared redist, which needs none) raises -- never a partial
        entitlement. Returns the enriched ``depot_keys`` dict.
        """
        gd = self.game_data or {}
        if not gd.get("from_omega_resume"):
            existing = gd.get("depot_keys")
            return existing if isinstance(existing, dict) else {}
        intent = gd.get("_omega_install_intent") if isinstance(gd.get("_omega_install_intent"), dict) else {}
        desired = [
            str(d).strip()
            for d in (desired_ids or intent.get("desired_depot_ids") or gd.get("selected_depots_list") or [])
            if str(d).strip().isdigit()
        ]
        depots = gd.get("depots")
        if not isinstance(depots, dict):
            depots = {}
            gd["depots"] = depots
        depot_keys = gd.get("depot_keys")
        if not isinstance(depot_keys, dict):
            depot_keys = {}
            gd["depot_keys"] = depot_keys
        resume_keys = gd.get("_resume_keys") if isinstance(gd.get("_resume_keys"), dict) else {}

        # Saved-spec fingerprints, read under the held finalize lease
        # (leased destination first, then the usual candidates).
        spec_fps: Dict[str, str] = {}
        _key_fingerprint = None
        try:
            from core.omega_resume import key_fingerprint as _kf, load_job_spec_file

            _key_fingerprint = _kf
            ordered: List[str] = []
            lease_dir = getattr(self, "_omega_finalize_lease_dir", None)
            if lease_dir:
                ordered.append(str(lease_dir))
            try:
                ordered.extend(str(c) for c in self._omega_output_candidates())
            except Exception:
                pass
            for cand in dict.fromkeys(ordered):
                spec = load_job_spec_file(cand)
                if spec is not None:
                    raw_fps = spec.get("key_fingerprints")
                    if isinstance(raw_fps, dict):
                        spec_fps = {
                            str(k).strip(): str(v).strip().lower()
                            for k, v in raw_fps.items()
                            if v
                        }
                    break
        except Exception as e:
            logger.debug(f"[PostInstall] Recovery key fingerprint load skipped: {e}")
        if spec_fps:
            gd["_resume_key_fingerprints"] = dict(spec_fps)

        try:
            from utils.yaml_config_manager import SHARED_REDISTS

            shared = {str(d) for d in SHARED_REDISTS}
        except Exception:
            shared = set()

        lookup_cache: Dict[str, Dict[str, str]] = {}

        def _lookup(did: str) -> Optional[str]:
            if "keys" not in lookup_cache:
                keys: Dict[str, str] = {}
                try:
                    from managers.depot_key_manager import DepotKeyManager

                    keys = DepotKeyManager().get_depot_keys(str(gd.get("appid") or "")) or {}
                except Exception as e:
                    logger.debug(f"[PostInstall] DepotKeyManager lookup skipped: {e}")
                    keys = {}
                try:
                    from utils.plugin_games import load_plugin_library

                    rec = (load_plugin_library() or {}).get(str(gd.get("appid") or ""), {})
                    if isinstance(rec, dict) and isinstance(rec.get("keys"), dict):
                        for k, v in rec["keys"].items():
                            keys.setdefault(str(k), v)
                except Exception as e:
                    logger.debug(f"[PostInstall] Prior plugin key record unreadable: {e}")
                lookup_cache["keys"] = {
                    str(k).strip(): str(v).strip()
                    for k, v in keys.items()
                    if v and str(v).strip()
                }
            return lookup_cache["keys"].get(did)

        missing: List[str] = []
        for did in desired:
            entry = depots.get(did)
            if not isinstance(entry, dict):
                entry = {}
                depots[did] = entry
            sources = (
                lambda: entry.get("key"),
                lambda: depot_keys.get(did),
                lambda: resume_keys.get(did),
                lambda: _lookup(did),
            )
            chosen = None
            for _src in sources:
                cand = _src()
                if not cand:
                    continue
                cand_text = str(cand).strip()
                if len(cand_text) != 64:
                    continue
                expected_fp = spec_fps.get(did)
                if expected_fp and _key_fingerprint is not None:
                    if _key_fingerprint(cand_text) != expected_fp:
                        continue
                chosen = cand_text
                break
            if chosen:
                entry["key"] = chosen
                depot_keys[did] = chosen
            elif did not in shared:
                missing.append(did)
        if missing:
            if required:
                raise RuntimeError(
                    "omega recovery lacks fingerprint-matched decryption keys "
                    f"for desired depot(s) {missing}; refusing partial entitlement"
                )
            logger.warning(
                "[PostInstall] Recovery depot-key enrichment incomplete for "
                "depot(s) %s; continuing best-effort (entitlement not required)",
                missing,
            )
        return depot_keys

    def _run_required_finalize_transaction(self):
        """Run every required post-download write + ack on THIS thread.

        Caller must hold the finalize lease on this thread (the worker
        acquired it before the phase-1 steps). Order is strict: a failure
        in any required section returns a failed outcome immediately —
        no later section (registration, ack, symlink restore) runs, the
        omega marker/intent are retained for a finalization-only retry,
        and the outcome's error prevents any success publication.

        Sections: SQLite upsert (strict, with branch/buildid/pin stamps
        synced and status-verified BEFORE the ack — a failed sync retains
        unacked recovery), install-path metadata, AT0-M registration when
        required, the REQUIRED durable omega ack (sidecar cleanup
        optional), then the non-fatal manifest-symlink restore.
        """
        gd = self.game_data or {}
        appid = ""
        is_stale = False

        def _cancelled_now() -> bool:
            ev = getattr(self, "_finalize_cancel_event", None)
            return bool(getattr(self, "is_cancelling", False) or (ev is not None and ev.is_set()))

        def _fail(message, *, cancelled=False):
            if not cancelled:
                self._finalize_error = str(message)
                logger.error(f"[PostInstall] Finalize transaction failed: {message}")
            return self._store_finalize_tx_outcome(
                ok=False,
                cancelled=cancelled,
                error=None if cancelled else str(message),
                appid=appid,
                is_stale=is_stale,
            )

        if getattr(self, "_finalize_error", None):
            return _fail(str(self._finalize_error))
        if _cancelled_now():
            return _fail("finalize transaction cancelled", cancelled=True)

        # Capture symlink targets before path metadata below overwrites
        # install_dir with the folder basename (historical phase-2 order).
        symlink_dirs = []
        for _cand in (gd.get("install_dir"), gd.get("game_path")):
            if _cand and str(_cand) not in symlink_dirs:
                symlink_dirs.append(str(_cand))

        # --- Required: SQLite upsert + build/branch/pin stamps ---
        if gd:
            raw_appid = gd.get("appid", "")
            if raw_appid and str(raw_appid) not in ("0", "N/A", "unknown"):
                appid = str(raw_appid)
                try:
                    is_stale = bool(self._is_stale_or_rollback_install())
                except Exception:
                    is_stale = False
                try:
                    from managers.db_manager import DatabaseManager
                    from utils.settings import get_settings

                    db = DatabaseManager()
                    settings = get_settings()
                    new_bid = gd.get("buildid")
                    job_meta_branch = (self.current_job_metadata or {}).get("branch")
                    qsettings_branch = settings.value(f"selected_branch/{appid}", "", type=str)
                    game_data_branch = gd.get("branch")
                    sel_b = job_meta_branch or qsettings_branch or game_data_branch or "public"
                    logger.info(
                        f"Branch stamp for {appid}: "
                        f"job_meta={job_meta_branch!r}, "
                        f"qsettings={qsettings_branch!r}, "
                        f"game_data={game_data_branch!r} "
                        f"→ selected='{sel_b}'"
                    )
                    settings.setValue(f"selected_branch/{appid}", sel_b)
                    settings.setValue(f"installed_branch/{appid}", sel_b)
                    b_dict = gd.get("branches", {}) if isinstance(gd.get("branches", {}), dict) else {}
                    target_bid = ""
                    if isinstance(b_dict, dict) and sel_b in b_dict:
                        b_entry = b_dict[sel_b]
                        if isinstance(b_entry, dict):
                            target_bid = str(b_entry.get("buildid", ""))
                    meta_bid = (self.current_job_metadata or {}).get("buildid")
                    final_bid = self._compute_final_buildid(
                        new_bid, meta_bid, target_bid, is_stale
                    )
                    if is_stale:
                        logger.info(
                            f"[JobFinished] Stale/rollback install for appid={appid}. "
                            f"Verified historical build ID: {final_bid or 'None (unmatched)'}"
                        )
                    else:
                        logger.info(f"[DEBUG_DEV] Standard install completed. final_bid: {final_bid}")

                    db_data = {
                        "appid": raw_appid,
                        "name": gd.get("game_name"),
                        "installdir": gd.get("installdir"),
                        "header_url": gd.get("header_url"),
                        "buildid": final_bid,
                        "depots": gd.get("depots", {}),
                    }
                    if gd.get("from_omega_resume"):
                        _intent = gd.get("_omega_install_intent")
                        _trusted: Dict[str, Any] = {}
                        try:
                            _trusted = self._trusted_resume_state()[3]
                        except Exception:
                            _trusted = {}
                        _merged, _prune = self._merge_resume_depots_for_db(
                            db,
                            appid,
                            db_data["depots"],
                            _intent if isinstance(_intent, dict) else None,
                            trusted_depots=_trusted,
                        )
                        db_data["depots"] = _merged
                        db.upsert_app_info(appid, db_data, prune_depots=_prune or None, strict=True)
                    else:
                        db.upsert_app_info(appid, db_data, strict=True)
                    logger.debug(f"Upserted updated app/manifest info to SQLite DB for appid={appid}")

                    self._apply_install_buildid_and_pin(
                        settings, appid, sel_b, final_bid, is_stale
                    )
                    if final_bid:
                        gd["buildid"] = str(final_bid)
                    if sel_b:
                        gd["installed_branch"] = sel_b
                    # Required persistence, verified BEFORE the durable
                    # ack: branch/build/pin stamps above are only queued
                    # in QSettings memory until sync(). If sync raises or
                    # reports a non-NoError status, _fail below retains
                    # recovery state (no registration, no ack) so a
                    # finalization-only retry can re-stamp idempotently.
                    settings.sync()
                    _qs_status = settings.status()
                    from PyQt6.QtCore import QSettings as _QSettings

                    if isinstance(_qs_status, _QSettings.Status):
                        if _qs_status != _QSettings.Status.NoError:
                            raise RuntimeError(
                                f"QSettings sync failed with status {_qs_status!r}"
                            )
                    elif isinstance(_qs_status, int) and not isinstance(_qs_status, bool):
                        if _qs_status != 0:
                            raise RuntimeError(
                                f"QSettings sync failed with status {_qs_status!r}"
                            )
                except Exception as e:
                    return _fail(f"database registration: {e}")

        if _cancelled_now():
            return _fail("finalize transaction cancelled", cancelled=True)

        # Install-path metadata population (best-effort reads; never fatal).
        if getattr(self, "current_dest_path", None) and gd:
            try:
                from utils.game_modes import find_accela_marker, resolve_install_layout
                from utils.paths import normalize_to_library_root

                is_standalone_inst, game_dir = resolve_install_layout(
                    self.current_dest_path, gd
                )
                if game_dir and os.path.isdir(game_dir):
                    gd["install_path"] = game_dir
                    gd["install_dir"] = os.path.basename(game_dir)
                    gd["is_installed"] = True
                    gd["installed"] = True
                    if is_standalone_inst:
                        gd["library_path"] = game_dir
                        gd["is_standalone"] = True
                        gd["is_accela_install"] = True
                        gd["source"] = "Standalone"
                    else:
                        lib_root = (
                            normalize_to_library_root(self.current_dest_path)
                            or self.current_dest_path
                        )
                        gd["library_path"] = lib_root
                        marker = find_accela_marker(game_dir)
                        if marker:
                            gd["accela_marker_path"] = marker
                            gd["depot_downloader_path"] = marker
                            gd["is_accela_install"] = True
                            if not (
                                gd.get("is_atom")
                                or gd.get("is_vapor")
                                or gd.get("is_plugin_game")
                            ):
                                gd["source"] = gd.get("source") or "ACCELA"
                        acf_candidate = os.path.join(
                            lib_root, "steamapps", f"appmanifest_{appid}.acf"
                        )
                        if os.path.isfile(acf_candidate):
                            gd["appmanifest_path"] = acf_candidate
            except Exception as _path_err:
                logger.debug(
                    f"[PostInstall] Could not populate install_path metadata: {_path_err}"
                )

        # --- Required (AT0-M jobs): plugin registration + SLS config sync ---
        if getattr(self, "current_dest_path", None) and gd and appid:
            should_sync_atom = bool(
                (self.current_job_metadata or {}).get("register_at0m")
                or gd.get("register_at0m")
                or gd.get("is_atom")
                or gd.get("is_plugin_game")
            )
            if should_sync_atom:
                try:
                    from utils.plugin_games import register_plugin_game
                    if gd.get("from_omega_resume"):
                        # Full desired scope keys first (sparse recovery
                        # depots would otherwise register a partial
                        # entitlement with unkeyed depots silently dropped).
                        _reg_intent = (
                            gd.get("_omega_install_intent")
                            if isinstance(gd.get("_omega_install_intent"), dict)
                            else {}
                        )
                        self._ensure_omega_recovery_depot_keys(
                            list(_reg_intent.get("desired_depot_ids") or [])
                        )
                    depots_meta = gd.get("depots") or {}
                    depot_keys = gd.get("depot_keys") or {}
                    if isinstance(depots_meta, dict):
                        for did, dinfo in depots_meta.items():
                            if isinstance(dinfo, dict) and dinfo.get("key"):
                                depot_keys.setdefault(str(did), dinfo["key"])

                    selected_depots = gd.get("selected_depots_list") or []
                    if not selected_depots:
                        selected_depots = list(depots_meta.keys()) or list(depot_keys.keys())

                    installdir = (
                        gd.get("installdir")
                        or gd.get("install_dir")
                        or ""
                    )
                    from utils.plugin_games import load_plugin_library
                    prior_record = load_plugin_library().get(str(appid), {})
                    # Saved job choices win over current settings and
                    # over the prior plugin record: the intent's
                    # DLC-only flag and mapped DLC selection (even
                    # an explicit empty list) are authoritative.
                    _sync_intent = (
                        gd.get("_omega_install_intent")
                        if isinstance(gd.get("_omega_install_intent"), dict)
                        else {}
                    )
                    if gd.get("from_omega_resume"):
                        _has_exact_mode = "is_dlc_only" in _sync_intent or any(
                            k in gd
                            for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
                        )
                        _has_exact_dlcs = (
                            "selected_dlcs" in _sync_intent
                            or "selected_dlc_appids" in gd
                            or "selected_dlcs" in gd
                        )
                        if not (_has_exact_mode and _has_exact_dlcs):
                            raise RuntimeError(
                                "legacy omega recovery lacks authoritative DLC selection; "
                                "refusing to infer DLC entitlements"
                            )
                    if "is_dlc_only" in _sync_intent:
                        sync_is_dlc_only = bool(_sync_intent.get("is_dlc_only"))
                    elif any(
                        k in gd
                        for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
                    ):
                        sync_is_dlc_only = any(
                            bool(gd.get(k))
                            for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
                        )
                    else:
                        sync_is_dlc_only = bool(prior_record.get("dlc_only", False))
                    if "selected_dlcs" in _sync_intent:
                        sync_dlc_appids = [str(d) for d in (_sync_intent.get("selected_dlcs") or [])]
                    elif "selected_dlc_appids" in gd:
                        sync_dlc_appids = [str(d) for d in (gd.get("selected_dlc_appids") or [])]
                    elif "selected_dlcs" in gd:
                        sync_dlc_appids = [str(d) for d in (gd.get("selected_dlcs") or [])]
                    else:
                        sync_dlc_appids = prior_record.get("dlc_appids", [])
                        if not sync_dlc_appids:
                            from utils.dlc_helpers import get_all_dlcs_for_app
                            discovered_dlcs = get_all_dlcs_for_app(str(appid), gd, allow_network=False)
                            sync_dlc_appids = [str(d["dlc_appid"]) for d in discovered_dlcs if d.get("dlc_appid")]
                    if not register_plugin_game(
                        appid=str(appid),
                        name=gd.get("game_name", f"App {appid}"),
                        depot_ids=selected_depots,
                        decryption_keys=depot_keys,
                        installdir=installdir,
                        dlc_appids=sync_dlc_appids,
                        is_dlc_only=sync_is_dlc_only,
                        app_token=gd.get("app_token") or gd.get("token"),
                    ):
                        raise RuntimeError(f"AT0-M registration failed for appid {appid}")
                    logger.info(f"[TaskManager] Successfully synchronized AT0-M / SLSsteam registration for {appid}")
                except Exception as _reg_err:
                    # Registration is a required write for AT0-M jobs:
                    # fail the transaction (and retain omega recovery
                    # state) instead of reporting a successful sync.
                    logger.warning(f"[TaskManager] Could not synchronize AT0-M registration: {_reg_err}")
                    return _fail(f"AT0-M registration: {_reg_err}")

        if _cancelled_now():
            return _fail("finalize transaction cancelled", cancelled=True)

        # The ack must be written by the lease-owning transaction thread;
        # anything else means the binding proof above no longer covers
        # this write and recovery state must be retained.
        if self._omega_binding_required():
            _lease_cm = getattr(self, "_omega_finalize_lease_cm", None)
            _lease_owner = getattr(self, "_omega_finalize_lease_owner", None)
            if _lease_cm is None or _lease_owner != threading.get_ident():
                return _fail(
                    "omega finalize lease not held by transaction thread; "
                    "refusing finalization ack"
                )

        # --- Required: durable omega ack (cleanup separate/optional) ---
        try:
            ack_ok = self._consume_omega_finalization_state()
        except Exception as _consume_err:
            return _fail(f"omega finalization ack: {_consume_err}")
        if ack_ok is not True or not getattr(self, "_omega_ack_ok", True):
            return _fail(
                "omega finalization ack refused; recovery state retained"
                + (f" ({self._omega_consume_error})" if getattr(self, "_omega_consume_error", None) else "")
            )

        # Optional flush ONLY: the required branch/build/pin stamps were
        # already synced and status-verified in the DB section above,
        # before this ack. This merely persists the recovery-registry
        # unregister inside consume; if it fails, the stale registry
        # entry only causes a rescan that the durable ack suppresses,
        # so it must not (and cannot) fail the completed transaction.
        try:
            from utils.settings import get_settings as _get_settings

            _get_settings().sync()
        except Exception as _flush_err:
            logger.warning(
                "[PostInstall] Optional post-ack settings flush failed "
                "(durable ack governs recovery): %s",
                _flush_err,
            )

        # Manifest symlink restore: non-fatal (historical semantics),
        # after the durable ack so no write precedes required success.
        try:
            from utils.manifest_resolver import restore_all_game_symlinks

            for _install_dir in symlink_dirs:
                if _install_dir and os.path.isdir(_install_dir):
                    restored_links = restore_all_game_symlinks(_install_dir)
                    if restored_links:
                        logger.info(f"Restored {len(restored_links)} symlinks for {gd.get('game_name', 'game')}")
        except Exception as e:
            logger.debug(f"Failed to restore symlinks in finalize transaction: {e}")

        return self._store_finalize_tx_outcome(
            ok=True, appid=appid, is_stale=is_stale
        )

    def _run_finalizer_transaction_on_worker_thread(self):
        """Direct-invocation shim for ``_finalize_job_logic``.

        Production completion always arrives here via the finalize
        worker (transaction already done), so this path only serves
        direct callers (steamless/achievement early callbacks and
        tests): the required transaction runs on a fresh worker thread
        under its own lease acquisition and is joined before the
        caller consumes the recorded outcome.
        """
        def _runner():
            try:
                if not self._ensure_omega_finalize_lease():
                    self._store_finalize_tx_outcome(
                        ok=False, error=getattr(self, "_finalize_error", None)
                    )
                    return
                self._run_required_finalize_transaction()
            except Exception as e:
                self._finalize_error = str(e)
                logger.error(f"[PostInstall] Finalize transaction runner failed: {e}", exc_info=True)
                if not getattr(self, "_finalize_tx_done", False):
                    self._store_finalize_tx_outcome(ok=False, error=str(e))
            finally:
                if not getattr(self, "_finalize_tx_done", False):
                    self._store_finalize_tx_outcome(
                        ok=False, error=getattr(self, "_finalize_error", None)
                    )
                self._release_omega_finalize_lease()

        worker = threading.Thread(
            target=_runner, daemon=True, name="FinalizeTxDirect"
        )
        worker.start()
        worker.join()

    def _finalize_acf_and_manifests(self, size_on_disk: int):
        # Resume executions may cover only the missing depots; finalization
        # owns the *full* desired installation from the persisted intent.
        # Promote game_data to the full view before any step below reads the
        # selection/manifests (depotcache copy, delta seed, ACF/metadata,
        # .depot tracking). Executed manifests win for executed depots.
        # Legacy resume jobs have no intent: the selection stays the
        # execution subset and _save_main_depot_info/write_accela_metadata
        # merge-preserve existing records instead of pruning/guessing.
        if self.game_data:
            intent = self.game_data.get("_omega_install_intent")
            if isinstance(intent, dict) and intent.get("desired_depot_ids"):
                effective_manifests = {
                    str(k): str(v)
                    for k, v in (intent.get("manifests") or {}).items()
                    if v is not None and str(v).strip()
                }
                for k, v in (self.game_data.get("manifests") or {}).items():
                    if v is not None and str(v).strip() and str(v) != "0":
                        effective_manifests[str(k)] = str(v)
                self.game_data["selected_depots_list"] = [
                    str(d) for d in intent["desired_depot_ids"]
                ]
                self.game_data["manifests"] = effective_manifests
                if intent.get("buildid") and not self.game_data.get("buildid"):
                    self.game_data["buildid"] = intent["buildid"]
            elif self.game_data.get("from_omega_resume"):
                # Legacy resume (no persisted intent): merge-preserve the
                # trusted on-disk installation records instead of letting
                # the execution subset shrink selection/manifests/buildid.
                self._promote_trusted_resume_state()

        # 1. Manifests → Steam's central depotcache FIRST, so they are in place
        #    before the SLS install|appid|index command fires. Without this,
        #    Steam has no depot fingerprints to verify local files against and
        #    falls back to "needs download" (blue Install button instead of Play).
        self._move_manifests_to_depotcache()

        # 2. Seed DDM delta cache (.DepotDownloader/ folder with .sha sidecars)
        #    This lets DepotDownloaderMod use the installed manifest as the
        #    "old" manifest on the next update, enabling true delta downloads.
        self._seed_ddm_delta_cache()

        # 3. ACF / SLS install trigger (must be last — depotcache must be ready)
        if self._create_acf_file(size_on_disk) is False:
            raise RuntimeError("Could not create or register the Steam appmanifest")

        # 4. Depot Info
        selected_depots = self.game_data.get("selected_depots_list", [])
        all_manifests = self.game_data.get("manifests", {})
        # Write the depot file whenever we know the selection, even if no manifest
        # map came back: otherwise a game with content changes but an empty
        # ``manifests`` dict keeps the stale manifest ids from an older install.
        if selected_depots:
            self._save_main_depot_info(self.game_data, selected_depots, all_manifests)

        # Required writes (ACF/registration + depot tracking) succeeded,
        # but the pending-finalization marker is NOT consumed here: late
        # DB/registration failures in the worker transaction must stay
        # retryable. The consume boundary is transaction success after
        # the DB upsert (see _run_required_finalize_transaction).
    def _persist_wrapper_metadata(self):
        """
        Persist wrapper metadata in the game's .DepotDownloader folder.
        Stores selected DLC IDs so uninstall can clean up AppList entries later.
        """
        if sys.platform != "win32":
            return

        if not self.game_data or not self.current_dest_path:
            return

        game_directory = get_game_directory(self.current_dest_path, self.game_data)
        selected_dlcs: List[str] = self.game_data.get("selected_dlcs") or []

        if persist_selected_dlcs(game_directory, selected_dlcs):
            appid = self.game_data.get("appid", "unknown")
            logger.debug(
                f"Persisted wrapper metadata for AppID {appid} with {len(selected_dlcs)} DLC ID(s)"
            )
    def _finalize_platform_specifics(self, config_enabled: bool):
        # 4. Linux Permissions
        if sys.platform != "linux":
            return

        self._set_linux_binary_permissions()
        # Config synchronization must not depend on the mode snapshot captured
        # when the job started. Branch/rollback jobs can enter ASSella mode with
        # a stale flag, but the existing SLS config is still the authoritative
        # entitlement store. config_enabled is the explicit user disablement:
        # skip only then. When enabled, the sync is best-effort for ordinary
        # ACF installs (Steam owns the manifest; no SLS entitlement needed)
        # and REQUIRED only where the job actually depends on SLS
        # entitlements (see _sls_entitlement_required).
        required = self._sls_entitlement_required()
        if config_enabled:
            self._add_appids_to_slssteam_config(required=required)
        elif required:
            raise RuntimeError(
                "SLSsteam config management is disabled, but this install "
                "requires SLS entitlements"
            )

    def _sls_entitlement_required(self) -> bool:
        """True when this job's install depends on SLSsteam entitlements.

        Required: DLC-only installs (no base ACF/install command --
        entitlement lives only in config), ACF-independent installs
        (Steam manifest creation is delegated to SLSsteam), and
        AT0-M/plugin registration jobs. Ordinary ACF installs need no
        SLS config at all and must complete on machines without one.
        Saved intent/game_data flags are authoritative for recovery;
        only fresh jobs fall back to the current DLC-only setting.
        """
        gd = getattr(self, "game_data", None) or {}
        intent = gd.get("_omega_install_intent")
        intent = intent if isinstance(intent, dict) else {}
        if "is_dlc_only" in intent:
            if bool(intent.get("is_dlc_only")):
                return True
        elif any(
            bool(gd.get(k))
            for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
        ):
            return True
        try:
            from utils.slssteam_integration import _experimental_mode_enabled

            if _experimental_mode_enabled():
                return True
        except Exception as err:
            logger.debug(f"[PostInstall] Experimental-mode check skipped: {err}")
        try:
            if is_slssteam_mode_enabled():
                return True
        except Exception as err:
            logger.debug(f"[PostInstall] SLSsteam-mode check skipped: {err}")
        meta = getattr(self, "current_job_metadata", None) or {}
        if (
            meta.get("register_at0m")
            or gd.get("register_at0m")
            or gd.get("is_atom")
            or gd.get("is_plugin_game")
        ):
            return True
        if not gd.get("from_omega_resume") and gd.get("appid"):
            try:
                from utils.dlc_helpers import is_dlc_only_mode

                if is_dlc_only_mode(str(gd.get("appid"))):
                    return True
            except Exception as err:
                logger.debug(f"[PostInstall] DLC-only mode lookup skipped: {err}")
        return False
    def _finalize_eosproxy(self):
        """Automatically detect and apply EOS proxy if enabled in settings."""
        if not (self.settings.value("enable_eosproxy_default", False, type=bool) and not self.is_cancelling and self.current_dest_path):
            return

        try:
            game_dir = get_game_directory(self.current_dest_path, self.game_data)
            if game_dir and os.path.isdir(game_dir):
                from utils.eos_detector import EOSDetector
                status = EOSDetector.get_proxy_status(game_dir)
                should_apply = False
                if isinstance(status, str):
                    should_apply = status in ("inactive", "stale")
                elif isinstance(status, dict):
                    should_apply = status.get("has_eos") and not status.get("has_proxy")

                if should_apply:
                    if EOSDetector.apply_proxy(game_dir):
                        logger.info(f"[TaskManager] Automatically applied EOSProxy to {game_dir}")
        except Exception as e:
            logger.debug(f"[TaskManager] Error applying EOSProxy: {e}")
    def _finalize_greenluma(self, config_enabled: bool):
        # 6. GreenLuma Files (Win32)
        if not (self.slssteam_mode_was_active and sys.platform == "win32"):
            return

        try:
            logger.info("Looking for Steam installation...")
            steam_path = steam_helpers.find_steam_install()
            if steam_path:
                logger.info(
                    f"Steam found at {steam_path}. Checking GreenLuma config..."
                )
                self._create_greenluma_applist_files(
                    steam_path, config_enabled=config_enabled
                )
                self._copy_greenluma_bin_files(
                    steam_path, config_enabled=config_enabled
                )
                logger.info("GreenLuma configuration check complete.")
            else:
                logger.warning(
                    "Steam installation not found, skipping GreenLuma config."
                )
        except OSError as e:
            logger.error(f"GreenLuma configuration failed: {e}", exc_info=True)

    def _is_stale_or_rollback_install(self) -> bool:
        """True when the finished job installed an older package.

        Covers a user-chosen rollback/pin and a bundle whose manifests simply
        lag behind live Steam (``is_bundle_stale``). Kept separate from the
        download-time ``_is_rollback`` flag, which now means a real user
        rollback only.
        """
        meta = self.current_job_metadata or {}
        game_data = self.game_data or {}
        return bool(
            meta.get("is_rollback")
            or meta.get("is_bundle_stale")
            or game_data.get("_is_rollback")
            or game_data.get("is_bundle_stale")
        )

    def _apply_install_update_status(self, appid: str, is_stale_or_rollback: bool) -> str:
        """Write the update cache status for a finished install.

        Handoff jobs defer to VaporWatcher (Steam is still downloading). A pinned
        older build is a deliberate freeze, so it reads ``up_to_date``; an unpinned
        older package reads ``update_available`` so the UI shows the pending update.
        Returns the status written (or ``"handoff"`` when deferred).
        """
        if getattr(self, "_is_handoff_job", False):
            logger.info(
                f"[JobFinished] Handoff job for appid={appid} — deferring up_to_date "
                "to VaporWatcher (Steam download still in progress)"
            )
            return "handoff"

        is_pinned = bool(
            (self.current_job_metadata or {}).get("pin_build")
            or (self.game_data or {}).get("pin_build")
            or (self.game_data or {}).get("_pin_build")
        )
        from utils.update_status_cache import get_update_cache
        cache = get_update_cache()
        if is_stale_or_rollback and not is_pinned:
            cache.set_status(appid, "update_available", {
                "reason": "Package installed from older bundle manifests",
            })
            cache.save_async()
            logger.info(f"[JobFinished] Stale bundle or rollback install for appid={appid} — marked 'update_available' in cache")
            return "update_available"

        cache.set_status(appid, "up_to_date")
        cache.save_async()
        logger.debug(f"Set update cache to up_to_date for freshly installed appid={appid}")
        return "up_to_date"

    @staticmethod
    def _compute_final_buildid(new_bid, meta_bid, target_bid, is_stale_or_rollback) -> str:
        """Resolve the build id to stamp for a finished install.

        For an older package only a verified numeric historical build id is
        accepted; falling back to the live branch id would poison the install.
        """
        if is_stale_or_rollback:
            cand_bid = new_bid or meta_bid
            text = str(cand_bid).strip() if cand_bid is not None else ""
            if text.isdigit() and text != "0":
                return text
            return ""
        return new_bid or meta_bid or target_bid or ""

    def _apply_install_buildid_and_pin(self, settings, appid, sel_b, final_bid, is_stale_or_rollback) -> None:
        """Stamp/clear ``installed_buildid`` and apply the user's pin choice.

        Shared by ``_finalize_job_logic`` so the poisoning guards are covered
        by unit tests that exercise this method directly rather than a copy.
        """
        from utils.build_identity import clear_installed_build, stamp_installed_build

        if final_bid:
            stamp_installed_build(appid, final_bid, branch=sel_b, settings=settings)
        elif is_stale_or_rollback:
            # No verified historical build id: drop any existing stamp so a
            # later manifest check cannot match the live build and report the
            # older install as up to date.
            clear_installed_build(appid, branch=sel_b, settings=settings)
            logger.info(
                f"[JobFinished] Cleared installed_buildid for appid={appid} because package "
                "manifests are older and exact historical build ID is unknown."
            )

        # Apply the user's pin choice for any pinned install, whether or not a
        # verified build id was resolved.
        meta = self.current_job_metadata or {}
        if "pin_build" not in meta:
            return
        should_pin = bool(meta["pin_build"])
        settings.setValue(f"pin_build/{appid}", should_pin)
        if not should_pin:
            return
        settings.setValue(f"exclude_from_update_all/{appid}", False)
        try:
            manifests_dir = Path(get_base_path()) / "hubcap_manifests"
            manifests_dir.mkdir(parents=True, exist_ok=True)
            if final_bid and self.current_job and os.path.exists(self.current_job):
                dest_zip = manifests_dir / f"accela_fetch_{appid}_build_{final_bid}.zip"
                shutil.copy(self.current_job, dest_zip)
                logger.info(f"Cached pinned manifest zip to {dest_zip}")
        except Exception as e:
            logger.warning(f"Failed to cache pinned manifest zip: {e}")

    @pyqtSlot()
    def _finalize_job_logic(self):
        """Called on Main Thread. Acts as a State Machine Conductor.

        Guard against being invoked more than once per step or when no job is active.

        The required-write transaction (DB upsert, registration, durable
        omega ack) has already run on the finalize worker thread under
        the held lease; this slot only consumes its recorded outcome.
        The failure/cancel gate runs BEFORE every remaining side effect
        (steamless, achievement wait, desktop shortcut, success
        publication): a refused ack, a failed required write or a
        binding failure finishes the job as failed with recovery state
        retained and nothing published.
        """
        if not self.is_processing:
            logger.warning("_finalize_job_logic called when no job is processing — ignoring duplicate callback")
            return

        if self._current_active_step is not None:
            logger.warning(f"_finalize_job_logic called while step '{self._current_active_step}' is still running — ignoring duplicate callback")
            return

        if getattr(self, "_finalize_worker_active", False):
            logger.debug(
                "_finalize_job_logic deferred: finalize worker transaction still running"
            )
            return

        if not getattr(self, "_finalize_tx_done", False):
            self._run_finalizer_transaction_on_worker_thread()

        _tx_outcome = getattr(self, "_finalize_tx_outcome", None) or {}
        finalize_error = getattr(self, "_finalize_error", None) or _tx_outcome.get("error")
        _cancel_event = getattr(self, "_finalize_cancel_event", None)
        _tx_cancelled = bool(_tx_outcome.get("cancelled")) or bool(
            getattr(self, "is_cancelling", False)
        ) or bool(_cancel_event is not None and _cancel_event.is_set())

        if finalize_error:
            # A finalisation failure is a failed install, not "Completed".
            self._job_failed = True
            logger.error(
                "Post-processing did not complete; refusing to mark the install "
                f"up-to-date: {finalize_error}"
            )
        if finalize_error or _tx_cancelled or getattr(self, "_job_failed", False):
            if _tx_cancelled and not finalize_error:
                logger.info("Finalization interrupted by cancellation; finishing job.")
            _release_lease = getattr(self, "_release_omega_finalize_lease", None)
            if callable(_release_lease):
                _release_lease()
            self.job_finished()
            return

        if self._should_prompt_for_steam_restart():
            self.main_window.job_queue.steam_restart_prompt_pending = True

        auto_run_steamless = self.settings.value("auto_run_steamless_post_install", True, type=bool)
        steamless_enabled = auto_run_steamless and self.settings.value("use_steamless", False, type=bool)
        steamless_aio_enabled = auto_run_steamless and self.settings.value("use_steamless_aio", False, type=bool)
        
        # Skip Steamless entirely if this is a DLC Only installation
        appid = self.game_data.get("appid") if self.game_data else None
        is_dlc_only = False
        if appid:
            from utils.dlc_helpers import is_dlc_only_mode
            is_dlc_only = is_dlc_only_mode(str(appid))

        # Recovery jobs never auto-run Steamless: it would write game
        # files on the Qt-phase path after the ack/lease release, keyed
        # off current-settings DLC state rather than the saved intent.
        # (Achievements already skip all recovery a fortiori.)
        if (steamless_enabled or steamless_aio_enabled) and not bool((self.game_data or {}).get("from_omega_resume")) and not self.is_cancelling and not getattr(self, "_finalize_error", None) and not self._is_current_job_linux() and not is_dlc_only:
            if "steamless" not in self._job_steps_completed:
                self._job_steps_completed.add("steamless")
                self._current_active_step = "steamless"
                self.main_window.drop_text_label.setText(
                    f"Running Steamless: {self.game_data.get('game_name', '')}"
                )
                self._start_steamless_processing(use_aio=steamless_aio_enabled)
                return

        achievements_enabled = self.settings.value(
            "generate_achievements", False, type=bool
        )
        if (
            achievements_enabled
            and not self.is_cancelling
            and self._achievements_allowed_for_job()
        ):
            if "achievements" not in self._job_steps_completed:
                if not self._slscheevo_completed:
                    logger.info("Waiting for parallel Steam achievement generation to complete...")
                    if self.main_window and hasattr(self.main_window, "simplified_terminal") and self.main_window.simplified_terminal:
                        self.main_window.simplified_terminal.set_stage_status("achievements", "in_progress", getattr(self, "_game_achievements_count", None))
                    self.main_window.drop_text_label.setText(
                        f"Waiting for achievements: {self.game_data.get('game_name', '')}"
                    )
                    self._current_active_step = "achievements"
                    self._waiting_for_achievements = True
                    return
                else:
                    self._job_steps_completed.add("achievements")

        if "desktop_shortcut" not in self._job_steps_completed:
            self._job_steps_completed.add("desktop_shortcut")
            self._maybe_create_desktop_shortcut(is_dlc_only)

        # Manifest symlink restore runs inside the worker transaction
        # (after the durable ack), never on this Qt thread.

        # --- PUBLISH SUCCESS ---
        # Reached only when the worker transaction recorded success:
        # every required write and the durable ack succeeded under the
        # lease. Publication (completed counter, up-to-date cache
        # status, history via job_finished) happens only now.
        logger.info("All post-processing steps complete. Finishing job.")
        _finalize_appid = str(_tx_outcome.get("appid") or "")
        _finalize_is_stale = bool(_tx_outcome.get("is_stale"))
        self.main_window.job_queue.jobs_completed_count += 1
        if _finalize_appid:
            final_status = self._apply_install_update_status(
                _finalize_appid, _finalize_is_stale
            )
            if final_status and final_status != "handoff":
                self.game_data["update_status"] = final_status
                gm = getattr(self.main_window, "game_manager", None)
                if gm:
                    existing = gm.get_game(_finalize_appid)
                    if existing:
                        existing["update_status"] = final_status
                    if hasattr(gm, "game_update_status_changed"):
                        gm.game_update_status_changed.emit(str(_finalize_appid), final_status)

        # Defer library rescan if more jobs are queued to prevent severe disk/I/O thrashing
        has_queued_jobs = False
        queue_mgr = getattr(self.main_window, "job_queue_manager", None)
        if queue_mgr and getattr(queue_mgr, "job_queue", None):
            has_queued_jobs = len(queue_mgr.job_queue) > 0

        from utils.settings import get_settings
        should_rescan = get_settings().value("rescan_library_after_download", True, type=bool)

        if not should_rescan:
            logger.info(
                "[PostInstall] Post-download library rescan disabled by user settings. Skipping full library scan."
            )
            if hasattr(self.main_window, "game_manager") and self.main_window.game_manager and self.game_data:
                try:
                    appid_str = str(self.game_data.get("appid", ""))
                    gm = self.main_window.game_manager
                    existing = gm.get_game(appid_str)
                    if existing:
                        gm.update_game(appid_str, self.game_data)
                    else:
                        gm.add_game(self.game_data)
                except Exception as _sync_err:
                    logger.debug(f"[PostInstall] Could not update in-memory game record: {_sync_err}")
        elif has_queued_jobs:
            logger.info(
                f"[PostInstall] Deferring library scan: {len(queue_mgr.job_queue)} job(s) remaining in queue."
            )
        else:
            self.main_window.game_manager.scan_steam_libraries_async()

        # Refresh title in the open game-details dialog immediately so the
        # branch suffix (e.g. "(beta)") updates live without a close/reopen.
        try:
            details_dlg = getattr(self.main_window, "_details_dialog", None)
            if details_dlg and str(getattr(details_dlg, "appid", "")) == str(appid):
                details_dlg.update_title()
        except Exception as _dt_err:
            logger.debug(f"Could not refresh details dialog title after install: {_dt_err}")

        _release_lease = getattr(self, "_release_omega_finalize_lease", None)
        if callable(_release_lease):
            _release_lease()
        self.job_finished()
    def _maybe_create_desktop_shortcut(self, is_dlc_only: bool) -> None:
        """Settings -> Downloads -> "Create a desktop shortcut after install" (as ACCELA did).

        Runs in the background and never holds up the rest of the install.
        """
        from utils import desktop_shortcuts
        from utils.game_modes import is_standalone_game

        if (self.is_cancelling or is_dlc_only or not self.game_data or not desktop_shortcuts.supported()
                or not self.settings.value(desktop_shortcuts.SETTING_AFTER_INSTALL, False, type=bool)):
            return

        if is_standalone_game(self.game_data):
            logger.info(
                f"[PostInstall] Skipping Steam desktop shortcut for standalone game "
                f"{self.game_data.get('appid')}"
            )
            return

        appid = str(self.game_data.get("appid") or "")
        name = self.game_data.get("game_name", "") or ""

        def _bg():
            try:
                ok, msg = desktop_shortcuts.create_shortcut(appid, name)
                (logger.info if ok else logger.warning)(f"[PostInstall] Desktop shortcut for {appid}: {msg}")
            except Exception as e:
                logger.warning(f"[PostInstall] Desktop shortcut for {appid} failed: {e}")

        threading.Thread(target=_bg, name="desktop-shortcut", daemon=True).start()

    def _should_prompt_for_steam_restart(self) -> bool:
        if self.is_cancelling:
            return False

        return self.slssteam_mode_was_active or self.library_mode_was_active
    def _trusted_resume_state(self):
        """Best-effort trusted install records for a legacy omega resume.

        Sources, lowest to highest precedence: the marker snapshot carried
        in ``game_data``, the game's ``metadata.json``, the ``<appid>.depot``
        tracking file, and the existing ACF's ``InstalledDepots``. Every
        source is optional; unreadable/mismatched-appid records are skipped
        rather than guessed from. Returns ``(desired, manifests, buildid,
        trusted_depots)`` where ``trusted_depots[did]`` may carry
        ``manifest_gid``/``size`` for the DB merge.
        """
        gd = self.game_data or {}
        appid = str(gd.get("appid") or "")
        desired: List[str] = []
        manifests: Dict[str, str] = {}
        trusted: Dict[str, Dict[str, Any]] = {}
        buildid = ""

        def _note(did, gid=None, size=None):
            did = str(did or "").strip()
            if not did.isdigit():
                return
            if did not in desired:
                desired.append(did)
            if gid is not None and str(gid).strip() and str(gid).strip() != "0":
                manifests[did] = str(gid).strip()
                trusted.setdefault(did, {}).setdefault("manifest_gid", str(gid).strip())
            if size is not None and str(size).strip():
                trusted.setdefault(did, {})["size"] = str(size).strip()

        # Marker snapshot (finalization-only legacy jobs).
        for did in gd.get("_omega_marker_desired_depots") or []:
            _note(did)
        for did, gid in (gd.get("_omega_marker_manifests") or {}).items():
            _note(did, gid)

        game_dir = ""
        try:
            game_dir = get_game_directory(getattr(self, "current_dest_path", "") or "", gd) or ""
        except Exception:
            game_dir = ""

        # metadata.json fallback record inside the game folder.
        if game_dir:
            try:
                from utils.assella_metadata import load_accela_metadata

                meta = load_accela_metadata(game_dir) or {}
                if meta.get("appid") and str(meta["appid"]) != appid:
                    meta = {}
            except Exception:
                meta = {}
            if meta:
                buildid = str(meta.get("buildid") or "")
                for did in meta.get("selected_depots_list") or []:
                    _note(did)

        # Central depot tracking file (<base>/depots/<appid>.depot).
        if appid:
            try:
                depot_file = Path(get_base_path()) / "depots" / f"{appid}.depot"
                if depot_file.is_file():
                    for line in depot_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        parts = [p.strip() for p in line.split(":")]
                        if len(parts) >= 2:
                            _note(parts[0], parts[1])
            except Exception as err:
                logger.debug(f"[PostInstall] Trusted depot tracking read skipped: {err}")

        # Existing ACF InstalledDepots (manifest + size are authoritative
        # for what Steam itself recorded).
        acf_candidates = []
        if appid:
            roots = []
            if getattr(self, "current_dest_path", None):
                roots.append(Path(str(self.current_dest_path)))
            if game_dir:
                roots.append(Path(game_dir).parent.parent)
                roots.append(Path(game_dir).parent)
            for root in roots:
                acf_candidates.append(root / "steamapps" / f"appmanifest_{appid}.acf")
        for acf_path in dict.fromkeys(acf_candidates):
            try:
                if not acf_path.is_file():
                    continue
                from utils.steam_acf import parse_acf_file

                parsed = parse_acf_file(str(acf_path)) or {}
                state = parsed.get("AppState") if isinstance(parsed.get("AppState"), dict) else parsed
                if not buildid and state.get("buildid"):
                    buildid = str(state["buildid"])
                for did, info in (state.get("InstalledDepots") or {}).items():
                    if isinstance(info, dict):
                        _note(did, info.get("manifest"), info.get("size"))
                    else:
                        _note(did)
            except Exception as err:
                logger.debug(f"[PostInstall] Trusted ACF read skipped ({acf_path}): {err}")
        return desired, manifests, buildid, trusted

    def _promote_trusted_resume_state(self):
        """Merge trusted on-disk records into ``game_data`` (legacy resume).

        Execution values always win; trusted records only fill the gaps
        (completed siblings, buildid, depot sizes) the execution subset
        cannot know about.
        """
        gd = self.game_data
        if not gd:
            return
        desired, manifests, buildid, trusted = self._trusted_resume_state()
        selected = list(desired)
        for did in [str(d) for d in (gd.get("selected_depots_list") or [])]:
            if did not in selected:
                selected.append(did)
        merged_manifests = dict(manifests)
        for did, gid in (gd.get("_omega_marker_manifests") or {}).items():
            if gid is not None and str(gid).strip() and str(gid).strip() != "0":
                merged_manifests.setdefault(str(did), str(gid).strip())
        for did, gid in (gd.get("manifests") or {}).items():
            if gid is not None and str(gid).strip() and str(gid).strip() != "0":
                merged_manifests[str(did)] = str(gid).strip()
        if selected:
            gd["selected_depots_list"] = selected
        if merged_manifests:
            gd["manifests"] = merged_manifests
        if buildid and not gd.get("buildid"):
            gd["buildid"] = buildid
        depots = gd.get("depots")
        if not isinstance(depots, dict):
            depots = {}
            gd["depots"] = depots
        for did, info in trusted.items():
            entry = depots.setdefault(str(did), {})
            if not isinstance(entry, dict):
                entry = {}
                depots[str(did)] = entry
            for key, value in info.items():
                entry.setdefault(key, value)

    @staticmethod
    def _merge_resume_depots_for_db(db, appid, execution_depots, intent=None, trusted_depots=None):
        """Merge execution depots into the DB record without shrinking it.

        With a full intent, the merged record is exactly the desired
        installation (deselected depots are pruned via the returned prune
        list); without one (legacy resume), existing/trusted/execution
        depots are unioned and nothing is pruned. Existing DB fields
        (sizes etc.) survive for completed siblings; execution fields
        (fresh keys) win for executed depots.
        """
        existing_depots: Dict[str, Any] = {}
        try:
            existing = db.get_app_info(str(appid), bypass_expiration=True) or {}
        except TypeError:
            try:
                existing = db.get_app_info(str(appid)) or {}
            except Exception:
                existing = {}
        except Exception:
            existing = {}
        if isinstance(existing, dict) and isinstance(existing.get("depots"), dict):
            existing_depots = {str(k): v for k, v in existing["depots"].items() if str(k).isdigit()}

        trusted_depots = trusted_depots or {}
        execution_depots = execution_depots or {}
        intent_manifests: Dict[str, str] = {}
        if isinstance(intent, dict) and intent.get("desired_depot_ids"):
            desired = [str(d) for d in intent["desired_depot_ids"]]
            intent_manifests = {
                str(k): str(v) for k, v in (intent.get("manifests") or {}).items() if v
            }
        else:
            desired = []
            for source in (existing_depots, trusted_depots, execution_depots):
                for did in source:
                    if str(did) not in desired:
                        desired.append(str(did))

        merged: Dict[str, Any] = {}
        for did in desired:
            entry: Dict[str, Any] = {}
            if isinstance(existing_depots.get(did), dict):
                entry.update(existing_depots[did])
            trusted_entry = trusted_depots.get(did) or {}
            if isinstance(trusted_entry, dict):
                for key, value in trusted_entry.items():
                    entry.setdefault(key, value)
            if did in intent_manifests:
                entry.setdefault("manifest_gid", intent_manifests[did])
            exec_entry = execution_depots.get(did) or {}
            if isinstance(exec_entry, dict):
                entry.update(exec_entry)
            merged[did] = entry
        prune = [did for did in existing_depots if did not in set(desired)]
        return merged, prune

    @staticmethod
    def _save_main_depot_info(game_data, selected_depots, all_manifests):
        # Persistence failures propagate: callers (the finalize worker) must
        # see a failed required write instead of a silently stale tracking
        # file, and the pending-finalization marker stays for a retry.
        appid = game_data.get("appid")
        if not appid or not selected_depots:
            return

        # Which depots this write may prune existing entries down to:
        # - full intent present: exactly the desired installation (a depot
        #   completed by an earlier attempt stays; only truly deselected
        #   depots are removed);
        # - legacy omega resume without intent: never prune — the execution
        #   subset is not the desired installation, so existing entries are
        #   merge-preserved;
        # - ordinary installs: the current selection (unchanged behavior).
        intent = game_data.get("_omega_install_intent")
        intent_desired = None
        if isinstance(intent, dict) and intent.get("desired_depot_ids"):
            intent_desired = [str(d) for d in intent["desired_depot_ids"]]
        if intent_desired:
            prune_set = set(intent_desired)
            effective_selected = intent_desired
            effective_manifests = {
                str(k): str(v)
                for k, v in (intent.get("manifests") or {}).items()
                if v is not None and str(v).strip()
            }
            effective_manifests.update(
                {str(k): str(v) for k, v in (all_manifests or {}).items() if v}
            )
        elif game_data.get("from_omega_resume"):
            prune_set = None
            effective_selected = [str(d) for d in selected_depots]
            effective_manifests = dict(all_manifests or {})
        else:
            prune_set = {str(d) for d in selected_depots}
            effective_selected = [str(d) for d in selected_depots]
            effective_manifests = dict(all_manifests or {})

        depots_dir = Path(get_base_path()) / "depots"
        depots_dir.mkdir(parents=True, exist_ok=True)
        depot_file = depots_dir / f"{appid}.depot"
        access_token = game_data.get("app_token", "")

        # Read existing entries to support multiple DLCs/depots
        existing_entries = {}
        if depot_file.exists():
            for line in depot_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = [p.strip() for p in line.split(":")]
                if len(parts) >= 2:
                    existing_entries[parts[0]] = line

        if prune_set is not None:
            for did in list(existing_entries.keys()):
                if did not in prune_set:
                    existing_entries.pop(did, None)

        for depot_id in effective_selected:
            manifest_id = effective_manifests.get(depot_id)
            if not manifest_id:
                continue
            if access_token:
                existing_entries[depot_id] = f"{depot_id}: {manifest_id}: {access_token}"
            else:
                existing_entries[depot_id] = f"{depot_id}: {manifest_id}"

        # Also update any existing depots that are present in all_manifests so
        # tracked depots do not retain stale manifests after an update.
        for did in list(existing_entries.keys()):
            if did in effective_manifests and effective_manifests[did]:
                if access_token:
                    existing_entries[did] = f"{did}: {effective_manifests[did]}: {access_token}"
                else:
                    existing_entries[did] = f"{did}: {effective_manifests[did]}"

        # Atomic replace: a crash or failed rename must never leave a
        # truncated tracking file behind (existing entries stay intact
        # until the new ones are durable).
        tmp_file = depot_file.with_name(f"{depot_file.name}.tmp.{os.getpid()}")
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                for entry_line in existing_entries.values():
                    f.write(entry_line + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, depot_file)
        except BaseException:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError as rm_err:
                logger.debug(f"[PostInstall] Temp depot file cleanup failed ({tmp_file}): {rm_err}")
            raise

    def _is_native_steam_download(self) -> bool:
        try:
            from core.tasks.native_steam_download_task import NativeSteamDownloadTask
            return isinstance(self.download_task, NativeSteamDownloadTask)
        except Exception as e:
            logger.debug(f"_is_native_steam_download check error: {e}")
            return False

    def _create_acf_file(self, size_on_disk):
        if not self.game_data or not self.current_dest_path:
            return True

        appid = self.game_data.get("appid")

        # If NativeSteamDownloadTask was used, Steam already natively generated the ACF
        # and manages the installation. Skip writing custom ACF and ACCELA metadata markers
        # to prevent subsequent library scans from misidentifying native games as ACCELA.
        if self._is_native_steam_download():
            logger.info(
                f"Native Steam download backend was used for {appid} - "
                "Steam natively generated the manifest. Skipping custom ACF and ACCELA metadata writing."
            )
            return True

        # 1. Always write/update our local metadata.json fallback for non-native downloads.
        #    A failed metadata write is a failed registration step: it must
        #    propagate as False so the job is not marked up-to-date on the
        #    strength of a half-registered install (a None return from
        #    write_accela_metadata is its failure signal).
        try:
            from utils.assella_metadata import write_accela_metadata

            if write_accela_metadata(self.current_dest_path, self.game_data, size_on_disk) is None:
                logger.error(f"Failed to write metadata JSON file for {appid}")
                return False
        except Exception as e:
            logger.error(f"Failed to write metadata JSON file: {e}")
            return False

        # Clear any newly installed/selected depots from missing_hubcap_depots tracking
        try:
            from managers.db_manager import DatabaseManager
            selected_dids = self.game_data.get("selected_depots_list") or []
            if selected_dids and appid:
                db = DatabaseManager()
                for s_did in selected_dids:
                    db.clear_missing_hubcap_depot(str(appid), str(s_did))
        except Exception as e:
            logger.debug(f"Failed to clear missing depots tracking for {appid}: {e}")

        # Saved per-job choices (omega intent / game_data) always win over
        # the *current* settings: a resume must reproduce the original
        # job's pin/DLC-only decision, not today's toggles.
        _intent = self.game_data.get("_omega_install_intent") if isinstance(self.game_data.get("_omega_install_intent"), dict) else {}
        _saved_pin = None
        if _intent.get("pin_build") is not None:
            _saved_pin = bool(_intent["pin_build"])
        elif self.game_data.get("pin_build") is not None:
            _saved_pin = bool(self.game_data.get("pin_build"))
        elif self.game_data.get("_pin_build") is not None:
            _saved_pin = bool(self.game_data.get("_pin_build"))
        _saved_dlc_only = None
        if "is_dlc_only" in _intent:
            _saved_dlc_only = bool(_intent.get("is_dlc_only"))
        elif any(k in self.game_data for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")):
            _saved_dlc_only = any(
                bool(self.game_data.get(k))
                for k in ("is_dlc_only", "_dlc_only", "dlc_only", "_lock_dlc_only")
            )

        # 2. If ACF-Independent mode is active, delegate manifest creation entirely to Steam natively.
        #    Exception: pinned/older builds must use the fallback ACF writer so the pinned buildid
        #    is preserved — the SLS pipe triggers Steam to fetch the latest PICS data, which would
        #    overwrite the pinned buildid and potentially queue an unwanted auto-update.
        try:
            from utils.slssteam_integration import (
                install_via_sls,
                _experimental_mode_enabled,
                _is_slssteam_available,
                warn_sls_unavailable,
                is_sls_filewatcher_dead,
            )
            if _experimental_mode_enabled():
                if appid:
                    _dlc_only_now = _saved_dlc_only
                    if _dlc_only_now is None:
                        from utils.dlc_helpers import is_dlc_only_mode
                        _dlc_only_now = is_dlc_only_mode(str(appid))
                    if _dlc_only_now:
                        logger.info("DLC Only mode active (ACF-Independent). Skipping base game install_via_sls.")
                        return True
                is_pinned = bool(
                    self.game_data.get("is_rollback")
                    or self.game_data.get("_is_rollback")
                )
                if _saved_pin is not None:
                    is_pinned = is_pinned or _saved_pin
                else:
                    is_pinned = is_pinned or bool(
                        self.game_data.get("pin_build") or self.game_data.get("_pin_build")
                    )
                    if appid and appid not in ("0", "N/A", "unknown"):
                        try:
                            from utils.settings import get_settings as _gs
                            is_pinned = is_pinned or _gs().value(
                                f"pin_build/{appid}", False, type=bool
                            )
                        except Exception as e:
                            logger.debug(f"[PostInstall] Pin build lookup skipped for {appid}: {e}")

                if is_pinned:
                    logger.info(
                        f"ACF-Independent Mode active but build is pinned for {appid} — "
                        "using fallback ACF writer to preserve pinned buildid"
                    )
                    # Fall through to step 3 (write_acf_file with pinned buildid)
                else:
                    logger.info("ACF-Independent Mode is active. Delegating manifest creation to Steam natively.")

                    # Precondition check: warn the user if SLSsteam filewatcher is dead or SLSsteam is not running
                    if is_sls_filewatcher_dead():
                        warning_msg = "SLSsteam Filewatcher crashed in Steam. Restart Steam"
                        logger.warning(f"WARNING: {warning_msg}")
                        if hasattr(self.main_window, "notify_sls_watcher_crashed_signal"):
                            self.main_window.notify_sls_watcher_crashed_signal.emit()
                    elif not _is_slssteam_available():
                        warning_msg = warn_sls_unavailable(context="post-install")
                        logger.warning(f"WARNING: {warning_msg}")

                    job_type = self.game_data.get("job_type", "download") if self.game_data else "download"
                    if job_type == "verify":
                        logger.info("Skipping SLS install API call for verify job — ACF already exists.")
                        return True
                    if appid and appid not in ("0", "N/A", "unknown"):
                        return bool(install_via_sls(
                            appid=str(appid),
                            game_name=self.game_data.get("game_name", ""),
                            library_path=self.current_dest_path or "",
                            main_window=self.main_window,
                            game_data=self.game_data,
                            size_on_disk=size_on_disk,
                        ))
                    return True
        except Exception as e:
            logger.error(f"Error in SLSsteam install flow for {appid}: {e}")
            return False


        # 3. Fallback: Write standard Steam .acf manifest file when experimental mode is disabled
        #    or when the build is pinned (to lock the buildid/InstalledDepots).
        if appid:
            is_dlc_only = _saved_dlc_only
            if is_dlc_only is None:
                from utils.dlc_helpers import is_dlc_only_mode
                is_dlc_only = is_dlc_only_mode(str(appid))
            if is_dlc_only:
                logger.info("DLC Only mode active. Skipping base game .acf manifest generation.")
                return True

        try:
            written = write_acf_file(
                self.current_dest_path,
                self.game_data,
                size_on_disk,
                # This fallback writes the ACF Steam itself will read, so it
                # must describe the depots we installed on every platform.
                # An empty InstalledDepots block is flagged as broken and makes
                # AT0-M adoption/verification think nothing was installed.
                include_depots=True,
            )
            if not written:
                logger.error(f"Could not write .acf manifest file for {appid}")
                return False
            logger.info(f"Generated .acf manifest file for {appid}")
            return True
        except Exception as e:
            logger.error(f"Error creating .acf file for {appid}: {e}")
            return False
    def _move_manifests_to_depotcache(self):
        if not self.game_data or not self.current_dest_path:
            return

        # Per-run handoff dir first; fixed shared dir is a legacy read-only
        # fallback (last) and is never deleted here.
        temp_manifest_dir = os.path.join(tempfile.gettempdir(), "mistwalker_manifests")
        owned_manifest_dir = self.game_data.get("_manifest_dir") or ""
        if os.path.normpath(owned_manifest_dir or temp_manifest_dir) == os.path.normpath(temp_manifest_dir):
            owned_manifest_dir = ""
        target_depotcache_dir = os.path.join(self.current_dest_path, "depotcache")

        # Copy to Steam's central depotcache if Let SLS handle ACF (experimental_acf_independent) is enabled
        try:
            from utils.settings import get_settings
            settings = get_settings()
            experimental_mode = settings.value("experimental_acf_independent", False, type=bool)
        except Exception:
            experimental_mode = False

        central_depotcache_dir = None
        if experimental_mode:
            from core.steam_helpers import find_steam_install
            steam_path = find_steam_install()
            if steam_path:
                central_depotcache_dir = os.path.join(steam_path, "depotcache")
                try:
                    os.makedirs(central_depotcache_dir, exist_ok=True)
                except Exception as e:
                    logger.error(f"Failed to create central depotcache directory: {e}")
                    central_depotcache_dir = None

        from utils.steam_manifest import get_install_folder_name
        install_folder = get_install_folder_name(self.game_data)
        game_ddm_dir = os.path.join(self.current_dest_path, "steamapps", "common", install_folder, ".DepotDownloader") if install_folder else ""

        global_manifests_dir = str(get_base_path() / "manifests")
        candidate_dirs = [d for d in (owned_manifest_dir, game_ddm_dir, global_manifests_dir, temp_manifest_dir) if d and os.path.exists(d)]

        try:
            os.makedirs(target_depotcache_dir, exist_ok=True)
            manifests_map = self.game_data.get("manifests", {})
            if not manifests_map:
                if owned_manifest_dir and os.path.exists(owned_manifest_dir):
                    shutil.rmtree(owned_manifest_dir, ignore_errors=True)
                return

            from utils.manifest_resolver import copy_validated_manifest

            for depot_id, manifest_gid in manifests_map.items():
                manifest_filename = f"{depot_id}_{manifest_gid}.manifest"
                dest_path = os.path.join(target_depotcache_dir, manifest_filename)

                # Find valid identity-verified source file across candidates
                source_path = None
                for c_dir in candidate_dirs:
                    cand = os.path.join(c_dir, manifest_filename)
                    if os.path.isfile(cand):
                        if central_depotcache_dir:
                            c_dst = os.path.join(central_depotcache_dir, manifest_filename)
                            try:
                                ok, reason, _ = copy_validated_manifest(
                                    cand,
                                    c_dst,
                                    expected_depot_id=depot_id,
                                    expected_manifest_id=manifest_gid,
                                    allow_zip=True,
                                )
                                if ok:
                                    logger.info(f"Copied manifest {manifest_filename} to Steam's central depotcache")
                                else:
                                    logger.warning(f"Skipping invalid manifest {cand} ({manifest_filename}): {reason}")
                                    continue
                            except Exception as e:
                                logger.error(f"Failed to copy manifest to central depotcache: {e}")

                        source_path = cand
                        break

                if source_path and (not os.path.exists(dest_path) or not os.path.samefile(source_path, dest_path)):
                    try:
                        ok, reason, _ = copy_validated_manifest(
                            source_path,
                            dest_path,
                            expected_depot_id=depot_id,
                            expected_manifest_id=manifest_gid,
                            allow_zip=True,
                        )
                        if not ok:
                            logger.warning(f"Skipped copying invalid manifest to target depotcache ({manifest_filename}): {reason}")
                    except Exception as e:
                        logger.error(f"Failed to copy manifest to target depotcache: {e}")

            if owned_manifest_dir and os.path.exists(owned_manifest_dir):
                shutil.rmtree(owned_manifest_dir, ignore_errors=True)
        except OSError as e:
            logger.error(f"Failed to move manifests to depotcache: {e}")
    def _seed_ddm_delta_cache(self):
        """
        Copy the newly installed manifest files into the game's .DepotDownloader/
        hidden folder and write .sha sidecar files alongside each one.

        DepotDownloaderMod-patched reads this folder to find the "old" manifest
        from the previously installed build. With this in place, the next update
        triggers a proper incremental delta download — only changed chunks are
        fetched instead of re-validating every file from scratch.

        File layout expected by DDM:
          {install_dir}/.DepotDownloader/{depotId}_{manifestId}.manifest
          {install_dir}/.DepotDownloader/{depotId}_{manifestId}.manifest.sha
        """
        import hashlib

        if not self.game_data or not self.current_dest_path:
            return

        manifests_map = self.game_data.get("manifests", {})
        if not manifests_map:
            return

        # Source: depotcache/ (manifests were just moved there)
        depotcache_dir = os.path.join(self.current_dest_path, "depotcache")
        # Derive the game install dir (steamapps/common/{installdir})
        from utils.steam_manifest import get_install_folder_name
        install_folder = get_install_folder_name(self.game_data)
        game_install_dir = os.path.join(
            self.current_dest_path, "steamapps", "common", install_folder
        )
        ddm_dir = os.path.join(game_install_dir, ".DepotDownloader")

        try:
            os.makedirs(ddm_dir, exist_ok=True)
        except OSError as e:
            logger.warning(f"Could not create .DepotDownloader dir for delta cache: {e}")
            return

        from utils.manifest_resolver import copy_validated_manifest

        seeded = 0
        for depot_id, manifest_gid in manifests_map.items():
            manifest_filename = f"{depot_id}_{manifest_gid}.manifest"
            candidates = [
                os.path.join(depotcache_dir, manifest_filename),
                str(get_base_path() / "manifests" / manifest_filename),
            ]
            dst = os.path.join(ddm_dir, manifest_filename)
            seeded_this = False
            any_exists = False
            for src in candidates:
                if not os.path.isfile(src):
                    continue
                any_exists = True
                try:
                    ok, reason, _ = copy_validated_manifest(
                        src,
                        dst,
                        expected_depot_id=depot_id,
                        expected_manifest_id=manifest_gid,
                        allow_zip=True,
                        write_sha=True,
                    )
                    if ok:
                        seeded += 1
                        seeded_this = True
                        logger.debug(f"Delta cache seeded: {manifest_filename} → .DepotDownloader/")
                        break
                    logger.warning(f"Delta cache skipped invalid candidate {src} for {manifest_filename}: {reason}")
                except OSError as e:
                    logger.warning(f"Failed to seed delta cache for {manifest_filename}: {e}")
            if not any_exists:
                logger.debug(f"Delta cache: manifest not found in depotcache, skipping: {manifest_filename}")
            elif not seeded_this:
                logger.warning(f"Delta cache: no valid identity-verified manifest available for {manifest_filename}")

        # Ensure .assella marker is written for ASSella managed games (never for AT0-M native Steam)
        if not self._is_native_steam_download():
            try:
                marker_file = os.path.join(game_install_dir, ".assella")
                if not os.path.exists(marker_file):
                    with open(marker_file, "w", encoding="utf-8") as f:
                        f.write(f"appid={self.game_data.get('appid')}\n")
            except Exception as e:
                logger.debug(f"Failed writing .assella marker: {e}")

        if seeded:
            logger.info(
                f"DDM delta cache seeded for {self.game_data.get('game_name', '?')} "
                f"({seeded} depot manifest(s)). Next update will use incremental delta download."
            )
    def _set_linux_binary_permissions(self):
        if not self.game_data or not self.current_dest_path:
            return

        game_directory = get_game_directory(self.current_dest_path, self.game_data)

        if os.path.exists(game_directory):
            self._run_chmod_recursive(game_directory)
    def _add_appids_to_slssteam_config(self, required: bool = False):
        """Sync SLS entitlements for this install.

        ``required`` is True only when the job actually depends on SLS
        entitlements (see _sls_entitlement_required): then a missing
        config, a refused sync, or a writer OSError fails the finalize
        transaction. When not required (ordinary ACF installs), the
        sync is best-effort registration only and never fails the job.
        """
        if not self.game_data or self._is_native_steam_download():
            return

        try:
            config_path = get_user_config_path()
            if not config_path.exists():
                if required:
                    raise RuntimeError(
                        f"SLSsteam config not found at {config_path}; "
                        "cannot synchronize required app entitlements"
                    )
                logger.debug(
                    "[SLS Sync] No SLSsteam config at %s; ordinary ACF "
                    "install does not depend on SLS entitlements, skipping",
                    config_path,
                )
                return

            main_appid = self.game_data.get("appid")
            game_name = self.game_data.get("game_name", "")
            if main_appid:
                # If game was previously tracked in AT0-M plugin_games, convert it to ACCELA mode
                try:
                    from utils.plugin_games import convert_plugin_game_to_accela, get_plugin_game
                    if get_plugin_game(str(main_appid), active_only=False):
                        logger.info(f"Converting previously registered plugin game {main_appid} to ACCELA managed mode")
                        convert_plugin_game_to_accela(str(main_appid))
                except Exception as e:
                    logger.debug(f"Could not convert plugin game {main_appid}: {e}")

                from utils.dlc_helpers import sync_dlc_only_sls_config

                # Omega recovery: pass the persisted intent's exact scope
                # explicitly (key-presence, so an explicit [] stays empty)
                # and never discover over the network. A legacy recovery
                # job without that exact persisted scope is refused here
                # rather than inferred from current settings; a False
                # result below fails the worker transaction before ack.
                _intent = self.game_data.get("_omega_install_intent")
                _intent = _intent if isinstance(_intent, dict) else {}
                if self.game_data.get("from_omega_resume") or _intent:
                    _exact_keys = ("selected_dlcs", "desired_depot_ids", "is_dlc_only")
                    if (
                        required
                        and self.game_data.get("from_omega_resume")
                        and not all(k in _intent for k in _exact_keys)
                    ):
                        raise RuntimeError(
                            "legacy omega recovery lacks authoritative persisted "
                            "DLC scope; refusing to infer DLC entitlements"
                        )
                    if self.game_data.get("from_omega_resume"):
                        # Supply fingerprint-matched keys for the entire
                        # desired scope (sparse recovery payloads carry
                        # only the executed subset in depots). This also
                        # forwards gd["_resume_key_fingerprints"] from
                        # the saved spec, read under the held lease.
                        # Missing keys fail only when entitlement is
                        # required; otherwise enrichment is best-effort.
                        self._ensure_omega_recovery_depot_keys(
                            list(_intent.get("desired_depot_ids") or []),
                            required=required,
                        )
                    _resume_keys_arg = self.game_data.get("_resume_keys")
                    synced = sync_dlc_only_sls_config(
                        config_path,
                        str(main_appid),
                        game_name,
                        self.game_data,
                        allow_network=False,
                        selected_dlcs=list(_intent.get("selected_dlcs") or []) if "selected_dlcs" in _intent else None,
                        desired_depot_ids=list(_intent.get("desired_depot_ids") or []) if "desired_depot_ids" in _intent else None,
                        is_dlc_only=bool(_intent.get("is_dlc_only")) if "is_dlc_only" in _intent else None,
                        # Full-scope fingerprint-matched resume keys
                        # (job.resume_matched_keys), never the execution
                        # subset; trusted prior ownership only.
                        resume_keys=dict(_resume_keys_arg) if isinstance(_resume_keys_arg, dict) and _resume_keys_arg else None,
                        owned_dlc_ids=self._trusted_prior_owned_dlc_ids()
                        if self.game_data.get("from_omega_resume")
                        else None,
                    )
                else:
                    synced = sync_dlc_only_sls_config(
                        config_path, str(main_appid), game_name, self.game_data
                    )
                if not synced:
                    if required:
                        raise RuntimeError(
                            f"SLS config synchronization failed for appid {main_appid}"
                        )
                    logger.warning(
                        "[SLS Sync] Synchronization refused/failed for AppID %s; "
                        "ordinary ACF install does not depend on SLS entitlements",
                        main_appid,
                    )
                    return
                logger.info(
                    "[SLS Sync] Completed config synchronization for AppID %s (result=%s)",
                    main_appid,
                    synced,
                )

        except OSError as e:
            if required:
                # A failed required entitlement write fails the finalize
                # transaction before ack instead of false success.
                raise RuntimeError(
                    f"SLS config synchronization failed: {e}"
                ) from e
            logger.warning(
                "[SLS Sync] Failed to add AppIDs to SLSsteam config "
                "(not required for this install): %s",
                e,
            )
    def _create_greenluma_applist_files(self, steam_path, config_enabled=True):
        if not config_enabled:
            return

        try:
            app_list_dir = os.path.join(steam_path, "AppList")
            if not os.path.exists(app_list_dir):
                os.makedirs(app_list_dir)

            if not self.game_data:
                return

            game_appid = self.game_data.get("appid")
            if not game_appid:
                return

            if not self._app_id_exists_in_applist(app_list_dir, game_appid):
                next_num = self._find_next_applist_number(app_list_dir)
                filepath = os.path.join(app_list_dir, f"{next_num}.txt")
                with open(filepath, "w", encoding="utf-8") as f:
                    f.write(game_appid)
                logger.info(
                    f"Created GreenLuma file: {filepath} for AppID: {game_appid}"
                )

            selected_dlcs: List[str] = self.game_data.get("selected_dlcs") or []
            for dlc_id in selected_dlcs:
                if not self._app_id_exists_in_applist(app_list_dir, dlc_id):
                    next_num = self._find_next_applist_number(app_list_dir)
                    filepath = os.path.join(app_list_dir, f"{next_num}.txt")
                    with open(filepath, "w", encoding="utf-8") as f:
                        f.write(str(dlc_id))
                    logger.info(f"Created GreenLuma file: {filepath} for DLC: {dlc_id}")

        except OSError as e:
            logger.error(f"Failed to create GreenLuma AppList files: {e}")
    @staticmethod
    def _copy_greenluma_bin_files(steam_path, config_enabled=True):
        if sys.platform != "win32":
            return
        if not config_enabled:
            return

        source_dir = Paths.deps()
        files_to_copy = ["NoQuestion.bin", "StealthMode.bin"]

        for filename in files_to_copy:
            source_path = os.path.join(source_dir, filename)
            dest_path = os.path.join(steam_path, filename)

            try:
                if os.path.exists(source_path):
                    if not os.path.exists(dest_path):
                        shutil.copy2(source_path, dest_path)
                        logger.info(f"Copied {filename} to Steam folder")
            except OSError:
                pass
    @staticmethod
    def _find_next_applist_number(app_list_dir):
        if not os.path.exists(app_list_dir):
            os.makedirs(app_list_dir)
            return 1
        max_num = 0
        try:
            for filename in os.listdir(app_list_dir):
                match = re.match(r"^(\d+)\.txt$", filename)
                if match:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
        except (OSError, ValueError):
            pass
        return max_num + 1
    @staticmethod
    def _app_id_exists_in_applist(app_list_dir, app_id_to_check):
        if not os.path.exists(app_list_dir):
            return False
        try:
            for filename in os.listdir(app_list_dir):
                if filename.lower().endswith(".txt"):
                    filepath = os.path.join(app_list_dir, filename)
                    try:
                        with open(filepath, "r", encoding="utf-8") as f:
                            if f.read().strip() == app_id_to_check:
                                return True
                    except OSError:
                        pass
        except OSError:
            pass
        return False
