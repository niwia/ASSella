import logging

from PyQt6.QtCore import QObject, QThread, QCoreApplication, pyqtSignal

from utils.main_thread import post_to_main_thread

logger = logging.getLogger(__name__)


def _is_deleted(obj) -> bool:
    """True when the C++ side of a QObject is already gone.

    Touching a deleted QObject's signal does not raise RuntimeError on every
    PyQt build - some versions segfault inside sip - so check before use.
    """
    if obj is None:
        return True
    try:
        from PyQt6 import sip
    except Exception:
        return False
    try:
        return sip.isdeleted(obj)
    except Exception:
        return False


class LatchSignal:
    """Signal wrapper that replays finished/error/completed if already emitted before connect."""
    def __init__(self, bound_signal, worker, signal_name):
        self._bound = bound_signal
        self._worker = worker
        self._name = signal_name

    @staticmethod
    def _marshal_to_main(slot):
        """Wrap a callable so it always runs on the Qt main thread.

        Worker-finished/error/completed signals are emitted on the QThread;
        bare lambdas and plain functions connected to them would otherwise
        execute (and touch Qt) on the worker thread. Bound methods of
        main-thread QObjects are already queued by Qt — the extra hop is
        harmless. See utils.main_thread for why QTimer.singleShot cannot be
        used here instead.
        """
        def _marshalled(*args, **kwargs):
            post_to_main_thread(slot, *args, **kwargs)

        return _marshalled

    def connect(self, slot):
        slot = self._marshal_to_main(slot)
        res = self._bound.connect(slot)
        if self._name == "finished" and getattr(self._worker, "_is_finished", False):
            val = self._worker._result
            post_to_main_thread(slot, val)
        elif self._name == "error" and getattr(self._worker, "_is_error", False):
            val = self._worker._error_val
            post_to_main_thread(slot, val)
        elif self._name == "completed" and getattr(self._worker, "_is_completed", False):
            post_to_main_thread(slot)
        return res

    def disconnect(self, *args, **kwargs):
        return self._bound.disconnect(*args, **kwargs)

    def emit(self, *args, **kwargs):
        return self._bound.emit(*args, **kwargs)


class Worker(QObject):
    _finished = pyqtSignal(object)
    _error = pyqtSignal(tuple)
    _completed = pyqtSignal()

    def __init__(self, target_func, *args, **kwargs):
        super().__init__()
        self.target_func = target_func
        self.args = args
        self.kwargs = kwargs
        self._is_finished = False
        self._is_error = False
        self._is_completed = False
        self._result = None
        self._error_val = None

        self.finished = LatchSignal(self._finished, self, "finished")
        self.error = LatchSignal(self._error, self, "error")
        self.completed = LatchSignal(self._completed, self, "completed")

    def run(self):
        func_name = self.target_func.__name__
        logger.debug(f"Worker starting execution of function: '{func_name}'")
        try:
            result = self.target_func(*self.args, **self.kwargs)
            self._result = result
            self._is_finished = True
            self._finished.emit(result)
            logger.debug(f"Worker finished function '{func_name}' successfully.")
        except BaseException as e:
            # Catch BaseException (not just Exception) so that gevent.timeout.Timeout
            # and similar non-Exception subclasses don't silently kill the thread
            # without emitting completed(), which would deadlock the job queue.
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            logger.error(
                f"An error occurred in worker function '{func_name}': {e}",
                exc_info=True,
            )
            import traceback

            self._error_val = (type(e), e, traceback.format_exc())
            self._is_error = True
            self._error.emit(self._error_val)
        finally:
            self._is_completed = True
            self._completed.emit()
            logger.debug(f"Worker completed task for function '{func_name}'.")


class TaskRunner(QObject):
    _active_runners = []
    _retiring_threads = set()
    _shutdown_hooked = False
    cleanup_complete = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None
        self.worker = None
        self._run_id = 0
        self.destroyed.connect(self._on_destroyed)

    def is_running(self) -> bool:
        """Return True if the runner currently has an active thread running."""
        return self._thread is not None and self._thread.isRunning()

    def run(self, target_func, *args, on_finished=None, on_error=None, on_completed=None, **kwargs):
        self._ensure_shutdown_hook()

        # Stop any active task on this runner before starting a new one
        if self._thread is not None and self._thread.isRunning():
            self.stop(wait_ms=300, terminate_on_timeout=False)

        # Allocate QThread independently (no QObject parent) so that if TaskRunner
        # is dereferenced or deleted while the worker finishes, QObject::deleteChildren
        # cannot destroy a running QThread and trigger Qt qFatal/SIGABRT.
        new_thread = QThread()
        new_worker = Worker(target_func, *args, **kwargs)
        self._thread = new_thread
        self.worker = new_worker
        new_worker.moveToThread(new_thread)

        # A superseded run must not reach the caller's slots. Filter in the slot
        # instead of disconnecting: Worker emits completed() from its own thread
        # at the very moment stop() runs, and disconnecting a signal while it is
        # being emitted from another thread segfaults inside Qt.
        self._run_id += 1
        run_id = self._run_id

        def _guard(slot):
            def _guarded(*args):
                if run_id != self._run_id or _is_deleted(self):
                    return None
                return slot(*args)

            return _guarded

        if on_finished is not None:
            new_worker.finished.connect(_guard(on_finished))
        if on_error is not None:
            new_worker.error.connect(_guard(on_error))
        if on_completed is not None:
            new_worker.completed.connect(_guard(on_completed))

        new_thread.started.connect(new_worker.run)
        new_worker.completed.connect(new_thread.quit)
        # Both objects belong to Python (neither was given a C++ parent), so
        # their lifetime is the reference count below. Posting deleteLater as
        # well deletes them twice: Qt frees the object from the deferred-delete
        # event while the wrapper still holds the pointer, and releasing the
        # last reference afterwards crashes inside ~QObject.

        def _handle_cleanup():
            if self._thread is new_thread:
                self._cleanup()

        new_thread.finished.connect(_handle_cleanup)
        new_thread.finished.connect(self.cleanup_complete)

        new_thread.start()
        logger.info(
            f"Task for function '{target_func.__name__}' has been started in a new thread."
        )

        if self not in TaskRunner._active_runners:
            TaskRunner._active_runners.append(self)

        return new_worker

    def stop(self, wait_ms=2000, terminate_on_timeout=False):
        """Stop the current task and clean up resources safely."""
        self._request_task_stop()
        self._run_id += 1
        thread = self._thread

        if thread is not None:
            try:
                thread.setParent(None)
            except Exception as e:
                logger.debug(f"Could not detach thread parent: {e}")

        if thread is not None and thread.isRunning():
            TaskRunner._retiring_threads.add(thread)
            try:
                def _on_retired_finished(t=thread):
                    TaskRunner._retiring_threads.discard(t)
                thread.finished.connect(_on_retired_finished)
            except (RuntimeError, Exception) as e:
                logger.debug(f"Could not connect retired thread finished: {e}")
            try:
                thread.quit()
                if wait_ms is None:
                    wait_ms = 2000
                if wait_ms > 0:
                    if thread.wait(wait_ms):
                        TaskRunner._retiring_threads.discard(thread)
                    else:
                        logger.debug("Thread did not finish in time during stop(), letting it exit in background.")
                # Note: When wait_ms <= 0 or wait timed out, the thread safely runs to completion
                # in the background while retained in _retiring_threads, avoiding thread.terminate()
                # which causes SIGABRT / C++ heap corruption on exit.
            except (RuntimeError, Exception) as e:
                logger.debug(f"Error during thread wait/quit in stop(): {e}")
        # Only drop our references once the thread has actually stopped. If it
        # is still running it stays reachable and will be cleaned up by the
        # finished->cleanup connection; nulling early would orphan the QThread.
        if thread is None or not thread.isRunning():
            self._cleanup()
        if self in TaskRunner._active_runners:
            TaskRunner._active_runners.remove(self)

    def _cleanup(self):
        if self.worker:
            func_name = self.worker.target_func.__name__
            logger.debug(f"Cleaning up TaskRunner instance for '{func_name}'.")
        else:
            logger.debug("Cleaning up TaskRunner instance for a completed task.")

        if self in TaskRunner._active_runners:
            TaskRunner._active_runners.remove(self)

        # Nullify references to prevent dangling references
        self._thread = None
        self.worker = None

    def _request_task_stop(self):
        """Attempt to call stop() on the bound task object if available."""
        try:
            if not self.worker:
                return
            bound_self = getattr(self.worker.target_func, "__self__", None)
            if bound_self and hasattr(bound_self, "stop"):
                bound_self.stop()
        except RuntimeError as e:
            logger.debug(f"Failed to request task stop: {e}")

    def _on_destroyed(self, _obj=None):
        try:
            self.stop(wait_ms=500, terminate_on_timeout=False)
        except RuntimeError as e:
            logger.debug(f"TaskRunner._on_destroyed ignored error: {e}")

    @classmethod
    def stop_all_active(cls):
        runners = list(cls._active_runners)
        for runner in runners:
            try:
                runner.stop(wait_ms=500, terminate_on_timeout=False)
            except RuntimeError as e:
                logger.debug(f"Failed to stop TaskRunner during shutdown: {e}")
        # Also wait (bounded) on threads that were retired earlier. Destroying a
        # QThread while it is still running aborts the process at exit.
        for thread in list(cls._retiring_threads):
            try:
                if thread.wait(1000):
                    cls._retiring_threads.discard(thread)
            except RuntimeError:
                cls._retiring_threads.discard(thread)

    @classmethod
    def _ensure_shutdown_hook(cls):
        if cls._shutdown_hooked:
            return

        app = QCoreApplication.instance()
        if app is None:
            return

        try:
            app.aboutToQuit.connect(cls.stop_all_active)
            cls._shutdown_hooked = True
        except RuntimeError as e:
            logger.debug(f"Failed to register shutdown hook: {e}")
