"""Plain-Python download status session (no Qt, no widgets).

One small state/actions interface owns the user-facing status of a normal
download job: its phase, progress, speed text, status line, pause/resume,
the cancel + delete-on-cancel consent decisions, completion/failure and
reset.  The session is deliberately dumb about presentation: every change
is handed to an injected host as an immutable :class:`DownloadStatusState`
snapshot, and every question is handed to the host as a
:class:`DownloadPrompt`.  The production host is the Qt adapter in
``managers.ui_state_manager``; tests drive the exact same session with a
recording fake host, without a ``MainWindow``.

The session is not thread-safe by design: callers must feed it from the
GUI thread.  ``TaskManager`` preserves the existing thread-safe dispatch
by queueing worker signals into GUI-thread slots that forward here.
"""

import logging
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Optional, Protocol, Tuple

logger = logging.getLogger(__name__)

# Phases
IDLE = "idle"
RUNNING = "running"
PAUSED = "paused"
CANCELLING = "cancelling"
COMPLETED = "completed"
FAILED = "failed"

# Prompt kinds
PROMPT_CANCEL = "cancel"
PROMPT_DELETE_ON_CANCEL = "delete_on_cancel"

YES = "yes"
NO = "no"


@dataclass(frozen=True)
class DownloadStatusState:
    """Immutable snapshot of everything the Qt adapter renders."""

    phase: str = IDLE
    progress: Optional[int] = None
    speed_text: str = ""
    stats: Optional[Dict[str, Any]] = None
    status_text: str = ""
    controls_visible: bool = False
    progress_visible: bool = False
    speed_visible: bool = False
    pause_label: str = "Pause"
    delete_on_cancel: Optional[bool] = None

    @property
    def paused(self) -> bool:
        return self.phase == PAUSED

    @property
    def active(self) -> bool:
        return self.phase in (RUNNING, PAUSED, CANCELLING)


@dataclass(frozen=True)
class DownloadPrompt:
    """A question for the host, mirroring ``core.verify_flow.VerifyPrompt``."""

    kind: str
    title: str
    message: str
    choices: Tuple[Tuple[str, Any], ...]
    default: Any = NO
    severity: str = "question"


@dataclass(frozen=True)
class CancelDecision:
    """Outcome of :meth:`DownloadStatusSession.request_cancel`."""

    confirmed: bool = False
    delete_on_cancel: Optional[bool] = None


class DownloadStatusHost(Protocol):
    """The small presentation surface a download status session may touch."""

    def render(self, state: DownloadStatusState) -> None:
        """Paint ``state`` (progress/speed/status line/controls/pause label)."""
        ...

    def ask(self, prompt: DownloadPrompt) -> Any:
        """Show ``prompt`` and return the chosen value (default on close)."""
        ...

    def show_error(self, title: str, message: str) -> None:
        """Show a blocking error dialog."""
        ...


class DownloadStatusSession:
    """Status + consent decisions for one normal download job.

    ``host`` is injected: the Qt adapter in production, a recording fake
    in tests.  Side effects that belong to the job lifecycle (stopping a
    worker, arming process-group cleanup, finalising) stay with the
    caller; this session only decides and advertises state.
    """

    def __init__(self, host: DownloadStatusHost) -> None:
        self._host = host
        self._state = DownloadStatusState()
        self._verb = "Downloading"
        self._job_label = ""
        # Lifecycle identity: bumped by start()/reset() only, so callers
        # can tell "the same job is still prompting" from "this job ended
        # (and possibly a new one began) while a modal was open".
        self._generation = 0

    @property
    def state(self) -> DownloadStatusState:
        return self._state

    @property
    def generation(self) -> int:
        return self._generation

    # -- lifecycle ---------------------------------------------------------

    def start(self, label: str = "", *, job_type: str = "download",
              job_label: Optional[str] = None) -> DownloadStatusState:
        self._generation += 1
        self._verb = "Validating" if job_type == "verify" else "Downloading"
        self._job_label = job_label if job_label is not None else label
        self._state = DownloadStatusState(
            phase=RUNNING,
            progress=0,
            speed_text="",
            status_text=f"{self._verb}: {label}",
            controls_visible=False,
            progress_visible=True,
            speed_visible=True,
            pause_label="Pause",
        )
        self._render()
        return self._state

    def show_controls(self) -> DownloadStatusState:
        """Reveal pause/cancel controls (task worker is running)."""
        if self._state.phase in (RUNNING, PAUSED):
            self._state = replace(
                self._state, controls_visible=True,
                pause_label="Resume" if self._state.paused else "Pause",
            )
            self._render()
        return self._state

    def reset(self) -> DownloadStatusState:
        """Back to idle: hide progress/speed/controls, clear texts."""
        self._generation += 1
        self._state = DownloadStatusState()
        self._job_label = ""
        self._render()
        return self._state

    # -- progress / speed --------------------------------------------------

    def set_progress(self, percent: Any) -> DownloadStatusState:
        if self._state.phase not in (RUNNING, PAUSED):
            return self._state
        try:
            value = max(0, min(100, int(percent)))
        except (TypeError, ValueError):
            return self._state
        if value != self._state.progress:
            self._state = replace(self._state, progress=value)
            self._render()
        return self._state

    def set_speed(self, text: Any) -> DownloadStatusState:
        if self._state.phase == IDLE:
            return self._state
        value = "" if text is None else str(text)
        if value != self._state.speed_text:
            self._state = replace(self._state, speed_text=value)
            self._render()
        return self._state

    def set_stats(self, stats: Any) -> DownloadStatusState:
        """Store the latest structured task stats (Omega route; None stays legacy)."""
        if self._state.phase == IDLE:
            return self._state
        value = dict(stats) if isinstance(stats, dict) else None
        if value != self._state.stats:
            self._state = replace(self._state, stats=value)
            self._render()
        return self._state

    # -- pause / resume ----------------------------------------------------

    def toggle_pause(
        self,
        on_toggle: Optional[Callable[[bool], None]] = None,
    ) -> Optional[bool]:
        """Flip running<->paused, returning the new paused flag.

        ``on_toggle`` runs the real task/monitor side effect *before* the
        state flips, so a failing toggle leaves status unchanged (the
        historical widget order).  Returns ``None`` when no download is
        active to toggle.
        """
        if self._state.phase not in (RUNNING, PAUSED):
            return None
        new_paused = self._state.phase == RUNNING
        if on_toggle is not None:
            on_toggle(new_paused)
        if new_paused:
            self._state = replace(
                self._state, phase=PAUSED, pause_label="Resume",
                status_text=f"Paused: {self._job_label}",
            )
        else:
            self._state = replace(
                self._state, phase=RUNNING, pause_label="Pause",
                status_text=f"{self._verb}: {self._job_label}",
            )
        self._render()
        return new_paused

    # -- cancel consent ----------------------------------------------------

    def request_cancel(self, display_name: str, *,
                       existing_install: bool = False,
                       on_confirmed: Optional[Callable[[], bool]] = None,
                       ) -> CancelDecision:
        """Ask cancel consent, then (when allowed) delete-on-cancel consent.

        A declined cancel changes nothing.  An existing installation is
        never asked about deletion and always keeps its files.

        Once the user confirms the cancel -- but *before* the delete
        question is shown -- the session flips to ``CANCELLING`` with the
        safe default of keeping files, and ``on_confirmed`` (TaskManager's
        ``is_cancelling`` / finalize-event / awaiting-stop flags) runs.
        A completion delivered while the delete modal is open therefore
        already looks like a cancellation, never a success to finalise.

        Identity is re-checked after every modal: if this job ended, the
        session was reset, or a new job replaced it while prompting
        (generation changed, or phase left the expected state), nothing
        further is applied and the decision is unconfirmed -- the ended
        or replacement job must not be mutated, stopped or deleted.
        """
        if self._state.phase not in (RUNNING, PAUSED):
            return CancelDecision()
        generation = self._generation
        answer = self._host.ask(self._cancel_prompt(display_name))
        if answer != YES:
            logger.info("[DownloadStatus] User declined to cancel the download")
            return CancelDecision()
        if self._generation != generation or (
            self._state.phase not in (RUNNING, PAUSED)
        ):
            return CancelDecision()
        if on_confirmed is not None and on_confirmed() is False:
            return CancelDecision()
        # Default keep, in effect before the delete question is asked.
        self._state = replace(
            self._state, phase=CANCELLING, delete_on_cancel=False,
        )
        self._render()
        if existing_install:
            return CancelDecision(confirmed=True, delete_on_cancel=False)
        delete = self.ask_delete_on_cancel(existing_install)
        if self._generation != generation or (
            self._state.phase != CANCELLING
        ):
            return CancelDecision()
        if delete:
            self._state = replace(self._state, delete_on_cancel=True)
            self._render()
        return CancelDecision(confirmed=True, delete_on_cancel=delete)

    def ask_delete_on_cancel(self, existing_install: bool) -> bool:
        return self._host.ask(self._delete_prompt(existing_install)) == YES

    def mark_cancelling(self) -> DownloadStatusState:
        if self._state.phase in (RUNNING, PAUSED):
            self._state = replace(self._state, phase=CANCELLING)
            self._render()
        return self._state

    # -- terminal events ---------------------------------------------------

    def complete(self, *, cancelled: bool = False) -> DownloadStatusState:
        if cancelled:
            return self.mark_cancelling()
        if self._state.phase in (RUNNING, PAUSED):
            self._state = replace(
                self._state, phase=COMPLETED, progress=100,
            )
            self._render()
        return self._state

    def fail(self, error_value: Any) -> DownloadStatusState:
        """Mark failed and show the error through the host."""
        self._state = replace(self._state, phase=FAILED)
        self._render()
        self._host.show_error(
            "Error", f"An error occurred: {error_value}"
        )
        return self._state

    # -- prompts (wording preserved from the old TaskManager dialogs) ------

    def _cancel_prompt(self, display_name: str) -> DownloadPrompt:
        return DownloadPrompt(
            kind=PROMPT_CANCEL,
            title="Cancel Job",
            message=(
                f"Are you sure you want to cancel the download for "
                f"'{display_name}'?"
            ),
            choices=(("Yes", YES), ("No", NO)),
            default=NO,
        )

    def _delete_prompt(self, existing_install: bool) -> DownloadPrompt:
        if existing_install:
            message = (
                "Existing installation detected. "
                "Delete files for this canceled job?"
            )
            default = NO
        else:
            message = "Delete partially downloaded files for this job?"
            default = YES
        return DownloadPrompt(
            kind=PROMPT_DELETE_ON_CANCEL,
            title="Cancel Download",
            message=message,
            choices=(("Yes", YES), ("No", NO)),
            default=default,
        )

    def _render(self) -> None:
        self._host.render(self._state)
