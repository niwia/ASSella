"""Consent prompt for Hubcap fallbacks requested from worker threads.

Core owns the policy and defaults to denying a fallback when no prompt is
registered. The UI installs this bridge once; it marshals a modal question onto
the Qt main thread and blocks the worker until the user answers.
"""

from __future__ import annotations

import threading
from typing import Optional

from PyQt6.QtCore import Q_ARG, QMetaObject, QObject, Qt, pyqtSlot
from PyQt6.QtWidgets import QApplication, QWidget

from ui.dialogs.themed_message_box import ThemedMessageBox


class _HubcapFallbackPrompt(QObject):
    """Main-thread-owned bridge that can be called synchronously by a worker."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._parent = parent
        self._answer = False

    def ask(self, reason: str) -> bool:
        if threading.current_thread() is threading.main_thread():
            return self._show(reason)

        QMetaObject.invokeMethod(
            self,
            "_show_slot",
            Qt.ConnectionType.BlockingQueuedConnection,
            Q_ARG(str, reason),
        )
        return self._answer

    @pyqtSlot(str)
    def _show_slot(self, reason: str) -> None:
        self._answer = self._show(reason)

    def _show(self, reason: str) -> bool:
        parent = self._parent
        if parent is None:
            app = QApplication.instance()
            parent = app.activeWindow() if app is not None else None

        reply = ThemedMessageBox.question(
            parent,
            "Use Hubcap fallback?",
            (
                f"{reason}\n\nA Hubcap API key is configured. "
                "Use Hubcap to generate this manifest?"
            ),
            ThemedMessageBox.StandardButton.Yes | ThemedMessageBox.StandardButton.No,
            ThemedMessageBox.StandardButton.No,
        )
        return reply == ThemedMessageBox.StandardButton.Yes


def install_hubcap_fallback_prompt(parent: Optional[QWidget] = None):
    """Register the app Hubcap fallback prompt and keep its bridge alive."""
    from core.manifest_provider import set_hubcap_fallback_prompt

    bridge = _HubcapFallbackPrompt(parent)
    if parent is not None:
        setattr(parent, "_hubcap_fallback_prompt_bridge", bridge)
    set_hubcap_fallback_prompt(bridge.ask)
    return bridge
