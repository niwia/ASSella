"""Run a prepared manifest dump and report back.

:mod:`manifest_dump` does the preparation - newest bundle, depot key, the
``.manifest`` inside it, the DepotDownloader command line. This is the other
half: show progress while preparing the manifest (including on-demand network
fetching) and running DepotDownloader to write the file listing, off the GUI
thread.

Dialogs offering the Browse Files button differ only in what they do with the
outcome. The run itself lives here once: preparation and downloading happen off
the GUI thread so the UI is never frozen, ``finished`` signals the outcome, and
the key file is cleaned up on failure.
"""

import logging
import os
import subprocess
import threading
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal

from ui.dialogs.themed_progress_dialog import ThemedProgressDialog

from ui.dialogs.depot_selection.manifest_dump import ManifestDump, ManifestDumpError, discard_keys_file

logger = logging.getLogger(__name__)

_MISSING_LISTING = "Failed to locate generated file list text file."


class _DumpThread(QThread):
    """Manifest preparation and DepotDownloader, off the GUI thread."""

    finished_signal = pyqtSignal(bool, str, object)

    def __init__(self, dump: Optional[ManifestDump] = None, app_id: str = "", depot_id: str = "", manifest_id: Optional[str] = None, parent=None):
        super().__init__(parent)
        self._dump = dump
        self._app_id = app_id
        self._depot_id = depot_id
        self._manifest_id = manifest_id
        self._proc = None
        self._cancel_event = threading.Event()

    def run(self):
        proxy_mgr = None
        dump = self._dump
        try:
            if dump is None:
                from ui.dialogs.depot_selection.manifest_dump import prepare_manifest_dump
                try:
                    dump = prepare_manifest_dump(self._app_id, self._depot_id, manifest_id=self._manifest_id)
                except ManifestDumpError as me:
                    self.finished_signal.emit(False, str(me), None)
                    return

            from core.download_engine import resolve_active_omega_binary
            from utils.helpers import get_dotnet_path, resource_path, get_dotnet_env

            manifest_file = getattr(dump, "manifest_file", None)
            omega_bin = resolve_active_omega_binary()
            using_omega = bool(
                omega_bin
                and manifest_file
                and os.path.isfile(manifest_file)
                and os.path.getsize(manifest_file) > 0
            )
            if (
                omega_bin
                and not using_omega
                and dump is not None
                and getattr(dump, "temp_dir", None)
                and os.path.isdir(dump.temp_dir)
                and getattr(dump, "manifest_file", None)
                and getattr(dump, "keys_path", None)
                and os.path.isfile(dump.keys_path)
            ):
                # No local manifest file on a real prepared dump: generate
                # one via the configured provider (at0-m/Steam CDN) instead
                # of falling straight back to the dotnet DDM listing path.
                # prepare_manifest_dump normally does this already; this
                # covers a file that vanished between prepare and run.
                # Gated on a real 64-hex key in the keys file so hermetic
                # fakes never trigger provider/network machinery.
                try:
                    import re as _re

                    keys_text = Path(dump.keys_path).read_text(
                        encoding="utf-8", errors="ignore"
                    )
                    m = _re.search(
                        rf"{int(dump.depot_id)};([0-9a-fA-F]{{64}})", keys_text
                    )
                    depot_key = m.group(1) if m else None
                    if not depot_key:
                        raise ValueError("no usable depot key in dump keys file")
                    from core.manifest_provider import generate_single_manifest

                    raw_manifest, gen_err = generate_single_manifest(
                        str(dump.depot_id),
                        str(dump.manifest_id),
                        depot_key=depot_key,
                    )
                    if raw_manifest:
                        from utils.manifest_resolver import write_validated_manifest_bytes

                        candidate_file = os.path.join(
                            dump.temp_dir,
                            f"{dump.depot_id}_{dump.manifest_id}.manifest",
                        )
                        ok, reason, _ = write_validated_manifest_bytes(
                            candidate_file,
                            raw_manifest,
                            expected_depot_id=dump.depot_id,
                            expected_manifest_id=dump.manifest_id,
                            allow_zip=True,
                            sanitize=True,
                        )
                        if ok:
                            manifest_file = candidate_file
                            using_omega = os.path.isfile(manifest_file)
                        else:
                            logger.warning(
                                f"[DumpRunner] Rejected invalid generated manifest for {dump.depot_id}_{dump.manifest_id}: {reason}"
                            )
                    else:
                        logger.debug(
                            f"[DumpRunner] Provider manifest generation unavailable ({gen_err}); falling back to DepotDownloader listing"
                        )
                except Exception as gen_exc:
                    logger.debug(
                        f"[DumpRunner] Provider manifest generation failed: {gen_exc}"
                    )
            if using_omega:
                cmd = [
                    omega_bin,
                    "list",
                    "-app", str(dump.app_id),
                    "-depot", str(dump.depot_id),
                    "-manifest", str(dump.manifest_id),
                    "-manifestfile", str(manifest_file),
                    "-depotkeys", str(dump.keys_path),
                    "-dir", str(dump.temp_dir),
                ]
            else:
                cmd = dump.command(
                    get_dotnet_path(),
                    resource_path(os.path.join("deps", "DepotDownloader.dll")),
                )

            if not using_omega:
                from utils.kuroko import resolve_stealth_proxy_url
                try:
                    proxy_url, proxy_mgr = resolve_stealth_proxy_url()
                    if proxy_url:
                        cmd.extend(["-proxy", proxy_url])
                except Exception as proxy_err:
                    logger.warning(
                        f"[DumpRunner] Stealth proxy setup failed for manifest dump, proceeding direct: {proxy_err}"
                    )
                    proxy_mgr = None

            env = get_dotnet_env()
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            if self._cancel_event.is_set():
                try:
                    self._proc.terminate()
                except Exception as e:
                    logger.debug(f"[DumpRunner] Error terminating cancelled DepotDownloader: {e}")
            _, stderr_out = self._proc.communicate()

            if self._cancel_event.is_set():
                if dump and hasattr(dump, "keys_path"):
                    discard_keys_file(dump.keys_path)
                self.finished_signal.emit(False, "", None)
                return

            if self._proc.returncode != 0:
                detail = (stderr_out or "").strip() or f"DepotDownloader exited with code {self._proc.returncode}"
                raise RuntimeError(detail)

            if not os.path.exists(dump.txt_path):
                discard_keys_file(dump.keys_path)
                self.finished_signal.emit(False, _MISSING_LISTING, None)
                return

            self.finished_signal.emit(True, "", dump)
        except Exception as ex:
            if dump and hasattr(dump, "keys_path"):
                discard_keys_file(dump.keys_path)
            self.finished_signal.emit(False, f"Failed to load file list: {ex}", None)
        finally:
            self._proc = None
            mgr, proxy_mgr = proxy_mgr, None
            if mgr is not None:
                try:
                    mgr.stop()
                except Exception as e:
                    logger.debug(f"[DumpRunner] Error stopping stealth proxy manager: {e}")

    def cancel(self):
        """Terminate the running DepotDownloader, if any (safe from the GUI thread)."""
        self._cancel_event.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception as e:
                logger.debug(f"[DumpRunner] Error terminating DepotDownloader: {e}")


class ManifestDumpRunner(QObject):
    """Prepares the manifest and writes the file listing, showing progress while it runs.

    Parent it to the dialog: the dialog then owns it, so closing the dialog
    leaves nothing running. Preparation and downloading run off the GUI thread
    so the UI never freezes.
    """

    finished = pyqtSignal(bool, str)

    def __init__(
        self,
        parent,
        dump: Optional[ManifestDump] = None,
        app_id: str = "",
        depot_id: str = "",
        manifest_id: Optional[str] = None,
    ):
        super().__init__(parent)
        self.dump = dump
        self._app_id = str(app_id)
        self._depot_id = str(depot_id)
        self._manifest_id = str(manifest_id) if manifest_id else None

    def start(self):
        progress = ThemedProgressDialog(
            "Loading file list from manifest...", "Cancel", 0, 0, self.parent()
        )
        progress.setWindowTitle("Loading Manifest")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.show()
        self._progress = progress

        thread = _DumpThread(
            dump=self.dump,
            app_id=self._app_id,
            depot_id=self._depot_id,
            manifest_id=self._manifest_id,
            parent=self,
        )
        thread.finished_signal.connect(self._on_thread_finished)
        progress.canceled.connect(thread.cancel)
        self._thread = thread
        thread.start()

    def _on_thread_finished(self, ok: bool, err: str, dump: Optional[ManifestDump]):
        from PyQt6 import sip

        if hasattr(self, "_progress") and self._progress and not sip.isdeleted(self._progress):
            try:
                self._progress.close()
            except Exception as e:
                logger.debug(f"[DumpRunner] Ignored error closing progress dialog: {e}")
        self.dump = dump

        message = ""
        if not ok:
            message = err
        elif not dump or not os.path.exists(dump.txt_path):
            message = _MISSING_LISTING

        if message and dump and hasattr(dump, "keys_path"):
            discard_keys_file(dump.keys_path)
        # ok is False on both failure and cancel; a cancel arrives with an empty
        # message so callers can stay silent instead of showing an error dialog.
        self.finished.emit(bool(ok) and not message, message)
