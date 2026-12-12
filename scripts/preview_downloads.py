#!/usr/bin/env python3
"""Standalone offline preview for the downloads widget.

This is a fictional, interactive demo only.  It drives the real
``core.download_status.DownloadStatusSession`` against
``ui.widgets.downloads_preview.DownloadsPreview`` through a small host
adapter (``render`` / ``ask`` / ``show_error``), so progress, pause/resume
and the themed cancel confirmations behave like the production session --
but nothing here downloads anything, touches files, calls Steam, or talks
to the network.  Cancelling in this preview never deletes (or creates)
anything; the "delete on cancel" answer is recorded by the session and
then deliberately ignored by the demo.

Run it like any other script (it puts ``src/`` on the path itself):

    python3 scripts/preview_downloads.py
    python3 scripts/preview_downloads.py --light --width 360
    python3 scripts/preview_downloads.py --screenshot /tmp/downloads.png

Keyboard: ``P`` pauses/resumes, ``C`` asks to cancel, and the preview's
Pause/Cancel buttons are ordinary focusable buttons (Tab to one, then
Space/Enter).
"""

import argparse
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6.QtCore import QTimer, Qt  # noqa: E402
from PyQt6.QtGui import QKeySequence, QShortcut  # noqa: E402
from PyQt6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget  # noqa: E402

from core.download_status import (  # noqa: E402
    CANCELLING,
    COMPLETED,
    FAILED,
    IDLE,
    NO,
    PAUSED,
    RUNNING,
    YES,
    DownloadStatusSession,
    DownloadStatusState,
)
from ui.dialogs.themed_message_box import ThemedMessageBox  # noqa: E402
from ui.widgets.downloads_preview import DownloadsPreview  # noqa: E402

DEMO_TITLE = (
    "ASSella Downloads Preview — Offline Demo "
    "(fictional download, no real files or actions)"
)

# The balanced sample job shown by the demo.
ACTIVE_NAME = "Northbound"
ACTION_LABEL = "Update"
TOTAL_GB = 8.0
SAMPLE_PERCENT = 63
SAMPLE_SPEED_MB_S = 12.4
SAMPLE_SPEED_TEXT = "12.4 MB/s"
QUEUE_ROWS: list[tuple[str, str]] = [
    ("Solar Drift", "Install"),
    ("Echo Valley", "Update"),
]

# Widget defaults (dark), and the light alternative for --light.
DARK_BACKGROUND = "#111318"
DARK_ACCENT = "#a1c9fd"
LIGHT_BACKGROUND = "#f5f7fa"
LIGHT_ACCENT = "#2563eb"

DEFAULT_WIDTH = 720
DEFAULT_HEIGHT = 520
TICK_MS = 140
RESTART_DELAY_MS = 2800

_INITIAL_NOTE = (
    "Offline demo: the progress below is simulated. Pause, resume and cancel "
    "only affect this preview — no files, downloads or Steam actions happen. "
    "Keys: P pause/resume, C cancel."
)


def downloaded_gb(percent: int) -> float:
    """Gigabytes represented by ``percent`` of the sample's 8 GB total."""
    clamped = max(0, min(100, int(percent)))
    return clamped / 100 * TOTAL_GB


def format_downloaded_size(percent: int) -> str:
    """e.g. the sample ``63`` -> ``"5.04 GB of 8 GB"``."""
    return f"{downloaded_gb(percent):.2f} GB of {TOTAL_GB:.0f} GB"


def remaining_minutes(percent: int) -> int:
    """Whole minutes left at the sample speed (0 at completion)."""
    if percent >= 100:
        return 0
    remaining_mb = (TOTAL_GB - downloaded_gb(percent)) * 1024
    return max(1, round(remaining_mb / SAMPLE_SPEED_MB_S / 60))


def subtitle_for_state(state: DownloadStatusState) -> str:
    """The active row's subtitle line for one session snapshot."""
    percent = state.progress or 0
    if state.phase == PAUSED:
        return f"{ACTION_LABEL} · Paused"
    if state.phase == CANCELLING:
        return f"{ACTION_LABEL} · Cancelled"
    if state.phase == COMPLETED:
        return f"{ACTION_LABEL} · Complete"
    if state.phase == FAILED:
        return f"{ACTION_LABEL} · Failed"
    return f"{ACTION_LABEL} · {remaining_minutes(percent)} min left"


def describe_active(state: DownloadStatusState) -> tuple[str, str, str]:
    """``(name, subtitle, detail)`` for :meth:`DownloadsPreview.set_active`."""
    return (
        ACTIVE_NAME,
        subtitle_for_state(state),
        format_downloaded_size(state.progress or 0),
    )


class DownloadsPreviewHost:
    """Qt host adapter: preview ``render`` plus themed ``ask``/``show_error``.

    Mirrors the production adapter in ``managers.ui_state_manager`` (the
    same ``Yes``/``No`` mapping onto ``ThemedMessageBox``), while recording
    every render/prompt/error so tests can drive the demo offline without
    opening a modal.  ``message_box_class`` is injectable for the same
    reason; ``ask_override``/``error_override``, when set, replace the
    themed dialog entirely.
    """

    def __init__(self, preview, parent_widget=None, *, message_box_class=None):
        self.preview = preview
        self.parent_widget = parent_widget
        self.message_box_class = message_box_class
        self.renders: list[DownloadStatusState] = []
        self.prompts: list = []
        self.errors: list[tuple[str, str]] = []
        self.active_calls: list[tuple[str, str, str]] = []
        self.last_state = None
        self.last_render_ms = 0.0
        self.ask_override = None
        self.error_override = None

    def _message_box(self):
        return self.message_box_class or ThemedMessageBox

    # -- DownloadStatusHost protocol ---------------------------------------

    def render(self, state: DownloadStatusState) -> None:
        started = time.perf_counter()
        self.last_state = state
        self.renders.append(state)
        self.preview.render(state)
        if state.phase != IDLE:
            active = describe_active(state)
            self.active_calls.append(active)
            self.preview.set_active(*active)
        self.last_render_ms = (time.perf_counter() - started) * 1000

    def ask(self, prompt) -> str:
        self.prompts.append(prompt)
        if self.ask_override is not None:
            return self.ask_override(prompt)
        box = self._message_box()
        default = box.StandardButton.Yes if prompt.default == YES else box.StandardButton.No
        reply = box.question(
            self.parent_widget,
            prompt.title,
            prompt.message,
            box.StandardButton.Yes | box.StandardButton.No,
            default,
        )
        return YES if reply == box.StandardButton.Yes else NO

    def show_error(self, title: str, message: str) -> None:
        self.errors.append((title, message))
        if self.error_override is not None:
            self.error_override(title, message)
            return
        self._message_box().critical(self.parent_widget, title, message)


class DownloadsPreviewDemoWindow(QWidget):
    """The offline demo window hosting one :class:`DownloadsPreview`.

    ``autostart=False`` builds the exact sample state without running the
    timer (used for ``--screenshot`` and by the tests, which then advance
    the simulation with :meth:`tick_once`).  ``loop`` restarts the sample
    a few seconds after it completes or is cancelled, so the interactive
    demo can be left running.
    """

    def __init__(
        self,
        *,
        light: bool = False,
        width: int = DEFAULT_WIDTH,
        autostart: bool = True,
        loop: bool = True,
        message_box_class=None,
        parent=None,
    ) -> None:
        if width <= 0:
            raise ValueError("width must be positive")
        super().__init__(parent)
        self._light = bool(light)
        self._auto_run = bool(autostart)
        self._loop = bool(loop)
        # ThemedMessageBox reads accent/background off its parent widget.
        self.background_color = LIGHT_BACKGROUND if light else DARK_BACKGROUND
        self.accent_color = LIGHT_ACCENT if light else DARK_ACCENT

        self.setWindowTitle(DEMO_TITLE)
        self.setObjectName("downloadsDemoWindow")

        self.preview = DownloadsPreview(
            background=self.background_color,
            accent=self.accent_color,
        )
        self.host = DownloadsPreviewHost(
            self.preview, self, message_box_class=message_box_class
        )
        self.session = DownloadStatusSession(self.host)
        self.last_cancel_decision = None
        self._queue_rows = list(QUEUE_ROWS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(self.preview, 1)
        self.note_label = QLabel(_INITIAL_NOTE)
        self.note_label.setWordWrap(True)
        self.note_label.setAccessibleName("Demo status note")
        layout.addWidget(self.note_label)

        text_color = "#17202b" if light else "#f2f4f8"
        self.setStyleSheet(
            f"QWidget#downloadsDemoWindow {{ background-color: {self.background_color}; }}"
            f"QWidget#downloadsDemoWindow QLabel {{ color: {text_color}; }}"
        )

        self.preview.pause_requested.connect(self._on_pause_requested)
        self.preview.cancel_requested.connect(self._on_cancel_requested)

        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self.tick_once)
        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.timeout.connect(self._restart_demo)

        # Keyboard operation that does not depend on button focus; the
        # buttons themselves remain Tab/Space operable as usual.
        self._pause_shortcut = QShortcut(QKeySequence("P"), self)
        self._pause_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._pause_shortcut.activated.connect(self._on_pause_requested)
        self._cancel_shortcut = QShortcut(QKeySequence("C"), self)
        self._cancel_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._cancel_shortcut.activated.connect(self._on_cancel_requested)

        self.resize(width, DEFAULT_HEIGHT)
        self._apply_sample_state()
        if self._auto_run:
            self.timer.start()

    # -- sample / simulation ------------------------------------------------

    def _apply_sample_state(self) -> None:
        """Reset the session to the exact balanced sample (63%, queued)."""
        self.preview.set_queue(list(self._queue_rows))
        self.session.start(ACTIVE_NAME, job_label=ACTIVE_NAME)
        self.session.show_controls()
        self.session.set_progress(SAMPLE_PERCENT)
        self.session.set_speed(SAMPLE_SPEED_TEXT)

    def tick_once(self) -> bool:
        """Advance the simulated download one percent. False when not running."""
        if self.session.state.phase != RUNNING:
            return False
        current = self.session.state.progress or 0
        nxt = min(100, current + 1)
        self.session.set_progress(nxt)
        if nxt >= 100:
            self.timer.stop()
            self.session.complete()
            self._set_note(
                "Demo download complete. This was simulated — nothing was "
                "downloaded or written to disk."
                + (" Restarting the sample shortly." if self._loop and self._auto_run else "")
            )
            if self._loop and self._auto_run:
                self._restart_timer.start(RESTART_DELAY_MS)
        return True

    def _restart_demo(self) -> None:
        self._restart_timer.stop()
        self.last_cancel_decision = None
        self._apply_sample_state()
        self._set_note(_INITIAL_NOTE)
        if self._auto_run:
            self.timer.start()

    def _set_note(self, text: str) -> None:
        self.note_label.setText(text)

    # -- preview signals ------------------------------------------------------

    def _on_pause_requested(self) -> None:
        if self.session.state.phase not in (RUNNING, PAUSED):
            return

        def stop_timer_when_pausing(paused: bool) -> None:
            if paused:
                self.timer.stop()

        result = self.session.toggle_pause(stop_timer_when_pausing)
        if result is None:
            return
        if result:
            self.session.set_speed("")
            self._set_note(
                "Paused. Press Pause/Resume again (or P) to continue the "
                "simulated download."
            )
        else:
            self.session.set_speed(SAMPLE_SPEED_TEXT)
            self._set_note("Resumed. The simulated download is running again.")
            if self._auto_run:
                self.timer.start()

    def _on_cancel_requested(self):
        """Safe cancel through the real session; never touches the filesystem."""
        if self.session.state.phase not in (RUNNING, PAUSED):
            return None

        def on_confirmed() -> bool:
            self.timer.stop()
            self._restart_timer.stop()
            return True

        decision = self.session.request_cancel(
            ACTIVE_NAME,
            existing_install=False,
            on_confirmed=on_confirmed,
        )
        self.last_cancel_decision = decision
        if decision.confirmed:
            self.timer.stop()
            self._set_note(
                "Demo cancelled. Whatever you chose about deleting partial "
                "files, this preview touched nothing — no real files exist "
                "here to delete."
                + (" Restarting the sample shortly." if self._loop and self._auto_run else "")
            )
            if self._loop and self._auto_run:
                self._restart_timer.start(RESTART_DELAY_MS)
        else:
            # Declined: the session is unchanged, so a running demo keeps
            # running (a paused one stays paused).
            self._set_note("Cancel declined — the simulated download continues.")
            if self._auto_run and self.session.state.phase == RUNNING:
                self.timer.start()
        return decision

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self.timer.stop()
        self._restart_timer.stop()
        super().closeEvent(event)


def save_screenshot(window, path) -> Path:
    """Show ``window`` and grab it to ``path`` (PNG). Returns the path."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    window.show()
    QApplication.processEvents()
    pixmap = window.grab()
    if pixmap.isNull() or not pixmap.save(str(target), "PNG"):
        raise OSError(f"failed to save screenshot to {target}")
    return target


def _positive_int(value: str) -> int:
    try:
        ivalue = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"width must be an integer, got {value!r}") from exc
    if ivalue <= 0:
        raise argparse.ArgumentTypeError("width must be positive")
    return ivalue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline ASSella downloads preview: a fictional simulated "
            "download. No real files, downloads or Steam actions."
        )
    )
    parser.add_argument(
        "--screenshot",
        metavar="PATH",
        default=None,
        help="save a PNG of the deterministic sample state to PATH and exit",
    )
    parser.add_argument(
        "--light",
        action="store_true",
        help="use the light theme instead of the dark default",
    )
    parser.add_argument(
        "--width",
        type=_positive_int,
        default=DEFAULT_WIDTH,
        help=f"window width in pixels (default {DEFAULT_WIDTH})",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.screenshot:
        # Headless-friendly: only the opt-in screenshot path defaults to a
        # virtual platform; interactive runs keep the real display plugin.
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    window = DownloadsPreviewDemoWindow(
        light=args.light,
        width=args.width,
        autostart=not args.screenshot,
        loop=not args.screenshot,
    )
    if args.screenshot:
        try:
            saved = save_screenshot(window, args.screenshot)
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            window.close()
            return 1
        print(f"Saved offline downloads preview screenshot to {saved}")
        window.close()
        return 0
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
