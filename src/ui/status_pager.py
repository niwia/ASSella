import os
import time
import json
import logging
import threading
import urllib.request
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy
from PyQt6.QtCore import Qt, pyqtSlot, pyqtSignal, QTimer
from utils.logger import qt_log_handler
from utils.settings import get_settings

logger = logging.getLogger(__name__)


class StatusPagerWidget(QFrame):
    """Unboxed Home headline: actionable update count at idle, live ticker otherwise.

    At rest the headline shows the real actionable count ("3 updates
    ready" / "1 update ready") or the ready line when nothing is pending.
    User-visible log/status messages take the headline transiently and it
    then reverts to the *latest* idle line. Warning/broadcast locks keep
    their priority throughout.
    """

    broadcast_signal = pyqtSignal(str, int, str)

    _IDLE_MSG = "Ready · Drag and drop a ZIP to install"

    # Transient messages revert to the idle line after this long; the
    # pager itself stays visible at idle (original always-on strip).
    _TRANSIENT_MS = 6000

    def __init__(self, parent=None):
        super().__init__(parent)
        # No fixed height/box: the pager row around it owns the padding
        # and the pill buttons set the row height.
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        # Fixed height: the headline never shifts the row below it when
        # switching between the large count and small ticker text.
        self.setFixedHeight(36)
        self._update_count = 0
        # "count" (idle actionable count) renders larger/semibold; every
        # other state ("ready" hint, transient log, warning) is small/medium.
        self._display_kind = "ready"
        self.last_msg = self._IDLE_MSG
        self._broadcast_active = False
        self._critical_warning_active = False
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._revert_to_idle)
        # Always visible: idle shows the count/ready line, warnings and
        # broadcasts temporarily replace it.
        self.setVisible(True)

        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(0)

        # Lazy import: ui.widgets.__init__ pulls in the whole dashboard,
        # which a bare pager (tests) should not need at module import.
        from ui.widgets.elided_label import ElidedLabel

        self.label = ElidedLabel(self.last_msg)
        self.label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.layout.addWidget(self.label)

        self.update_style()

        # Connect to the live log stream handler
        qt_log_handler.new_record.connect(self.on_new_log)

        # Connect broadcast signal and trigger background fetch
        self.broadcast_signal.connect(self._handle_broadcast)
        self._fetch_remote_broadcast()

    def _fetch_remote_broadcast(self) -> None:
        """Asynchronously check for active developer broadcast announcements."""
        def _worker():
            url = os.environ.get(
                "ASSELLA_BROADCAST_URL",
                f"https://raw.githubusercontent.com/niwia/ASSella/beta/broadcast.json?t={int(time.time())}",
            )
            try:
                # Support both local file paths (for testing) and HTTP(S) URLs
                if url.startswith("file://") or url.startswith("/"):
                    local_path = url.replace("file://", "")
                    with open(local_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                else:
                    from utils.network_status import is_internet_available

                    if not is_internet_available():
                        return
                    req = urllib.request.Request(
                        url,
                        headers={"User-Agent": "ASSella-Client", "Cache-Control": "no-cache"},
                    )
                    with urllib.request.urlopen(req, timeout=2.5) as resp:
                        if resp.status == 200:
                            data = json.loads(resp.read().decode("utf-8"))
                        else:
                            return

                if data.get("active", False):
                    msg = str(data.get("message", "")).strip()
                    if msg:
                        dur = int(data.get("duration", 15))
                        lvl = str(data.get("level", "warning")).lower()
                        self.broadcast_signal.emit(msg, dur, lvl)
            except Exception as e:
                logger.debug(f"Remote broadcast check skipped/failed: {e}")

        threading.Thread(target=_worker, daemon=True).start()

    def _idle_text(self) -> str:
        """The rest-state headline for the latest actionable count."""
        if self._update_count == 1:
            return "1 update ready"
        if self._update_count > 1:
            return f"{self._update_count} updates ready"
        return self._IDLE_MSG

    def _show_idle(self) -> None:
        """Show the idle headline for the latest count (locks permitting)."""
        self._hide_timer.stop()
        self._display_kind = "count" if self._update_count > 0 else "ready"
        self.last_msg = self._idle_text()
        self.label.setText(self.last_msg)
        self.label.setStyleSheet("")
        self.update_style()
        self.setVisible(True)

    def set_update_count(self, count) -> None:
        """Record the actionable update count.

        Idle headlines update immediately; a transient ticker, warning or
        broadcast keeps the headline until it expires, then the revert
        shows this latest count.
        """
        try:
            count = max(0, int(count))
        except (TypeError, ValueError):
            count = 0
        changed = count != self._update_count
        self._update_count = count
        if (
            self._broadcast_active
            or self._critical_warning_active
            or self._hide_timer.isActive()
        ):
            return
        # Stats refreshes are frequent during a check; only repaint the
        # idle headline when the count (or the shown line) actually moved.
        shown = getattr(self.label, "full_text", self.label.text())
        if changed or shown != self._idle_text():
            self._show_idle()

    # Alias matching the terminal's "total updates" vocabulary.
    set_idle_count = set_update_count

    def _revert_to_idle(self) -> None:
        """Clear any transient message and return to the visible idle line."""
        if self._broadcast_active or self._critical_warning_active:
            return
        self._show_idle()

    # Back-compat alias for older callers/tests.
    _hide_to_idle = _revert_to_idle

    def _warning_label_style(self) -> str:
        """Amber ticker style, nudged readable on the current canvas."""
        from PyQt6.QtGui import QColor

        from ui.theme import _readable_on

        settings = get_settings()
        bg = QColor(str(settings.value("background_color", "#111318") or "#111318"))
        if not bg.isValid():
            bg = QColor("#111318")
        amber = _readable_on(QColor("#FFB84D"), bg, 4.5).name()
        return (
            f"color: {amber}; font-size: 13px; font-weight: 500;"
            " border: none; background: transparent;"
        )

    @pyqtSlot(str, int, str)
    def _handle_broadcast(self, message: str, duration: int, level: str) -> None:
        """Display high-priority broadcast announcement and lock status bar for specified duration."""
        if self._critical_warning_active and level not in ("critical", "emergency"):
            return
        self._broadcast_active = True
        self._hide_timer.stop()
        formatted = message.upper()
        self.last_msg = formatted
        self.label.setText(formatted)
        self.setVisible(True)

        if level in ("warn", "warning", "error", "critical"):
            self._display_kind = "warning"
            self.label.setStyleSheet(self._warning_label_style())
        else:
            self._display_kind = "log"
            self.label.setStyleSheet("")
            self.update_style()

        # Automatically expire after duration (defaults to 15s)
        QTimer.singleShot(max(1, duration) * 1000, self._on_broadcast_expired)

    def _on_broadcast_expired(self) -> None:
        """Revert broadcast back to regular log stream and default styling."""
        self._critical_warning_active = False
        self._broadcast_active = False
        self.label.setStyleSheet("")
        self.update_style()
        self._show_idle()

    def set_status(self, message: str, force: bool = False, is_warning: bool = False) -> None:
        """Programmatically set the status message on the pager.

        Idle prompts (empty / drag-and-drop hints) restore the visible
        ready line; anything else shows transiently, then reverts to it.
        """
        if self._broadcast_active and not force:
            return
        text = str(message or "").strip()
        if not text or text == self._IDLE_MSG or text.lower().startswith("drag and drop"):
            if not self._broadcast_active:
                self._hide_timer.stop()
                self._revert_to_idle()
            return
        # Keep the caller's casing: transient ticker stays sentence-case
        # text, while warnings/broadcasts above still get the bold amber
        # treatment that marks them as important. The ElidedLabel clips
        # to the headline width and carries the full text in its tooltip.
        self.last_msg = text
        self.label.setText(self.last_msg)
        self.setVisible(True)
        if is_warning:
            self._display_kind = "warning"
            self.label.setStyleSheet(self._warning_label_style())
        elif not self._broadcast_active:
            self._display_kind = "log"
            self.label.setStyleSheet("")
            self.update_style()
        self._hide_timer.start(self._TRANSIENT_MS)

    @pyqtSlot(str)
    def show_warning_str(self, message: str) -> None:
        """Display a prominent warning status locked for 30 seconds."""
        self.show_warning(message, 30)

    @pyqtSlot(str, int)
    def show_warning(self, message: str, duration: int = 30) -> None:
        """Display a prominent warning status locked for duration seconds."""
        self._critical_warning_active = True
        self._handle_broadcast(message, duration, "critical")

    @pyqtSlot(object)
    def on_new_log(self, payload) -> None:
        """Show user-facing log events on the single-line status strip.

        Selection is by intent, not by wording. The handler marks each record
        with ``user_visible``; this previously had to substring-match the
        message against a list of keywords, which dropped real events when the
        wording drifted and flickered noise whenever a line happened to contain
        a word like "run" or "start".

        Accepts a plain string too so a caller pushing text directly still works.
        """
        if self._broadcast_active:
            return

        if isinstance(payload, dict):
            if not payload.get("user_visible"):
                return
            msg = str(payload.get("text", "")).strip()
            is_warn_log = int(payload.get("level", logging.INFO)) >= logging.WARNING
        else:
            # Back-compat path: no metadata, so be conservative and only surface
            # genuine warnings rather than showing every line that reaches us.
            msg = str(payload or "").strip()
            is_warn_log = "[WARNING]" in msg.upper() or "[ERROR]" in msg.upper()
            if not is_warn_log:
                return

        if not msg:
            return

        # The Qt formatter already prefixes warnings; strip it so the label is
        # just the sentence.
        if msg.startswith("[") and "]" in msg:
            idx = msg.find("]")
            if msg[1:idx].upper() in ("INFO", "WARNING", "ERROR", "CRITICAL", "DEBUG"):
                is_warn_log = is_warn_log or msg[1:idx].upper() in (
                    "WARNING",
                    "ERROR",
                    "CRITICAL",
                )
                msg = msg[idx + 1 :].strip()

        if "crashed" in msg.lower() or "filewatcher" in msg.lower():
            is_warn_log = True

        # Single-line display is the label's job now (ElidedLabel keeps
        # the full message in its tooltip instead of a hard truncation).
        self.set_status(msg, is_warning=is_warn_log)

    def update_style(self) -> None:
        """Apply theme choices to the unboxed headline text."""
        settings = get_settings()
        bg_color = settings.value("background_color", "#111318")
        ui_mode = settings.value("ui_mode", "default")

        from PyQt6.QtGui import QFontDatabase
        from utils.helpers import get_base_path

        if ui_mode == "sonic":
            sonic_path = get_base_path() / "src" / "res" / "sonic" / "sonic-1-hud-font.otf"
            if sonic_path.exists():
                QFontDatabase.addApplicationFont(str(sonic_path))
            font_family = "'Sonic 1 HUD Font', 'Courier New', monospace"
        else:
            current_font = settings.value("font", "Open Sans")
            if current_font.lower() in ("trixiecyrg-plain", "trixiecyrg-plain regular", "trixie"):
                current_font = "Open Sans"
            font_family = f"'{current_font}', 'Open Sans', 'Google Sans', sans-serif"

        # Calmer type scale: the actionable count is the one larger,
        # semibold headline (18px); the ready hint, transient logs and
        # warnings sit smaller at medium weight (13px) so switching
        # states never jumps around the row.
        if getattr(self, "_display_kind", "ready") == "count":
            pager_size, pager_weight = 18, 600
        else:
            pager_size, pager_weight = 13, 500

        # Unboxed: transparent on the canvas (the row owns padding), with
        # primary canvas ink — the reference headline is plain ink, not
        # accent-coloured LCD text.
        from PyQt6.QtGui import QColor

        from utils.color_utils import get_best_foreground_color

        bg_q = QColor(str(bg_color))
        if not bg_q.isValid():
            bg_q = QColor("#111318")
        ink = get_best_foreground_color(
            bg_q.name(), dark_color="#171a21", light_color="#f1f2f5"
        )
        self.setStyleSheet(
            f"""
            StatusPagerWidget {{
                background: transparent;
                border: none;
                margin: 0px;
            }}
            QLabel {{
                color: {ink};
                font-family: {font_family};
                font-size: {pager_size}px;
                font-weight: {pager_weight};
                border: none;
                background: transparent;
            }}
        """
        )
        _label = getattr(self, "label", None)
        if _label is None:
            return
        if getattr(self, "_display_kind", "ready") == "warning":
            # Refresh the readable amber for the (possibly new) canvas.
            _label.setStyleSheet(self._warning_label_style())
        # The font size just changed: re-elide the stored full text to
        # the width actually available (tooltip follows via ElidedLabel).
        full = getattr(_label, "full_text", "")
        if full:
            _label.setText(full)
