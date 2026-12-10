"""Lightweight gevent-backed `eventemitter` compatibility layer.

Allows ``steam[client]`` to initialize in environments (such as system
Python 3.14 or Arch's ``python-steam`` package) where ``steam``,
``gevent``, ``wsproto``, and ``protobuf`` are present without the
``gevent-eventemitter`` distribution.

When upstream ``gevent-eventemitter`` is installed it is always used
untouched. Explicit blocks via ``sys.modules['eventemitter'] = None`` are
also respected so unavailability tests keep exercising the degraded path.
"""

from __future__ import annotations

import logging
import sys
import types
from collections import defaultdict
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


def _build_eventemitter_class(gevent_mod, async_result_cls, gevent_timeout_cls):
    class EventEmitter:
        """API-compatible subset of ``eventemitter.EventEmitter`` over gevent."""

        _wait_for_callbacks = False

        def __init__(self, wait_for_callbacks: bool = False):
            self._wait_for_callbacks = wait_for_callbacks
            self._callbacks: dict[Any, list[tuple[Callable[..., Any], bool]]] = defaultdict(list)
            self._waiters: dict[Any, list[Any]] = defaultdict(list)

        def _cb_map(self) -> dict[Any, list[tuple[Callable[..., Any], bool]]]:
            # Lazy init: subclasses like steam.core.cm.CMClient do not call super().__init__().
            callbacks = self.__dict__.get("_callbacks")
            if callbacks is None:
                callbacks = defaultdict(list)
                self.__dict__["_callbacks"] = callbacks
            return callbacks

        def _waiter_map(self) -> dict[Any, list[Any]]:
            waiters = self.__dict__.get("_waiters")
            if waiters is None:
                waiters = defaultdict(list)
                self.__dict__["_waiters"] = waiters
            return waiters

        def on(self, event: Any, callback: Optional[Callable[..., Any]] = None):
            def _register(fn: Callable[..., Any]):
                self._cb_map()[event].append((fn, False))
                return fn

            if callback is None:
                return _register
            _register(callback)
            return self

        def once(self, event: Any, callback: Optional[Callable[..., Any]] = None):
            def _register(fn: Callable[..., Any]):
                self._cb_map()[event].append((fn, True))
                return fn

            if callback is None:
                return _register
            _register(callback)
            return self

        def add_listener(self, event: Any, listener: Callable[..., Any]):
            return self.on(event, listener)

        def remove_listener(self, event: Any, listener: Callable[..., Any]) -> None:
            callbacks = self._cb_map()
            entries = callbacks.get(event)
            if not entries:
                return
            for i, (fn, _is_once) in enumerate(entries):
                if fn == listener:
                    del entries[i]
                    break
            if not entries:
                callbacks.pop(event, None)

        def remove_all_listeners(self, event: Any = None) -> None:
            callbacks = self._cb_map()
            if event is None:
                callbacks.clear()
                return
            callbacks.pop(event, None)

        def count_listeners(self, event: Any) -> int:
            return len(self._cb_map().get(event, ()))

        def emit(self, event: Any, *args: Any, **kwargs: Any) -> None:
            waiters = self._waiter_map().pop(event, [])
            for ar in waiters:
                if not ar.ready():
                    ar.set(args)

            callbacks = self._cb_map()
            entries = callbacks.get(event)
            if not entries:
                return
            snapshot = list(entries)
            remaining = []
            greenlets = []
            for fn, is_once in snapshot:
                if not is_once:
                    remaining.append((fn, False))
                greenlets.append(gevent_mod.spawn(fn, *args, **kwargs))
            extra = [item for item in callbacks.get(event, ()) if item not in snapshot]
            if remaining or extra:
                callbacks[event] = remaining + extra
            else:
                callbacks.pop(event, None)

            if self._wait_for_callbacks and greenlets:
                gevent_mod.joinall(greenlets)

        def wait_event(
            self,
            event: Any,
            timeout: Optional[float] = None,
            raises: bool = False,
        ):
            # Register as a real once-listener, not a side table: steam-py
            # gates message parsing on count_listeners(emsg) (e.g. CMClient
            # only parses ChannelEncryptResult when a waiter exists), so a
            # waiter invisible to count_listeners leaves msg.body unparsed
            # and breaks the login handshake live.
            ar = async_result_cls()

            def _cb(*cb_args):
                if not ar.ready():
                    ar.set(cb_args)

            self.once(event, _cb)
            try:
                return ar.get(timeout=timeout)
            except gevent_timeout_cls:
                self.remove_listener(event, _cb)
                if raises:
                    raise
                return None

    return EventEmitter


def ensure_eventemitter() -> bool:
    """Ensure ``import eventemitter`` resolves when ``gevent`` is available.

    Returns True if upstream ``eventemitter`` is already importable or the
    gevent-backed fallback module was registered. Returns False if
    ``eventemitter`` was explicitly blocked (``None`` in ``sys.modules``) or if
    ``gevent`` itself is unavailable.
    """
    if "eventemitter" in sys.modules:
        return sys.modules["eventemitter"] is not None

    try:
        __import__("eventemitter")
        return True
    except ImportError as err:
        logger.debug(
            f"[EventEmitterCompat] Native eventemitter missing ({err}); probing gevent fallback"
        )

    try:
        import gevent
        import gevent.event
        import gevent.timeout
    except ImportError as err:
        logger.debug(f"[EventEmitterCompat] gevent unavailable for fallback: {err}")
        return False

    mod = types.ModuleType("eventemitter")
    emitter_cls = _build_eventemitter_class(
        gevent,
        gevent.event.AsyncResult,
        gevent.timeout.Timeout,
    )
    mod.EventEmitter = emitter_cls
    mod.GeventEventEmitter = emitter_cls
    sys.modules["eventemitter"] = mod
    logger.debug(
        "[EventEmitterCompat] Registered built-in gevent EventEmitter fallback for steam[client]."
    )
    return True
