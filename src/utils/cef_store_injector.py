"""Standalone CEF WebSocket injector for Steam's Store webview.

Connects directly to Steam's CEF remote debugging port (8080-8082) when
``store_patch.is_enabled()`` is True and Uran (Decky) is not already managing
the Store button. Injects an "Add to at0-m" button into Steam Store pages and
triggers ASSella's AT0-M registration when clicked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional, Set
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_ASSELLA_ADD_TAG = "ASSELLA_ADD:"
_ASSELLA_REFETCH_TAG = "ASSELLA_REFETCH:"
_POLL_INTERVAL_SEC = 3.0
_CONNECT_TIMEOUT_SEC = 5.0


def _extract_appid(url: str) -> str:
    parsed = urlparse(str(url or ""))
    path = parsed.path or str(url or "")
    m = re.match(r"^/app/(\d+)", path)
    return m.group(1) if m else ""


def _build_inject_script() -> str:
    """Return the self-contained DOM injection script for Steam Store pages."""
    return f"""(function() {{
  try {{
    var ASSELLA_ADD_TAG = {json.dumps(_ASSELLA_ADD_TAG)};
    var ASSELLA_REFETCH_TAG = {json.dumps(_ASSELLA_REFETCH_TAG)};
    var BASE_BLUE_BG = 'rgba(103, 193, 245, 0.2)';
    var BASE_BLUE_HOVER_BG = 'linear-gradient(-60deg, #417a9b 5%, #67c1f5 95%)';
    var TEXT_COLOR = '#67c1f5';
    var TEXT_HOVER_COLOR = '#ffffff';

    function getState() {{
      if (!window.__assellaStoreState) {{
        window.__assellaStoreState = {{
          appId: '',
          label: 'Add to at0-m',
          tooltip: 'Add game to at0-m library',
          actionTag: ASSELLA_ADD_TAG,
          clickLabel: 'Adding...',
          locked: false
        }};
      }}
      return window.__assellaStoreState;
    }}

    function makeButton(text, tag, clickLabel, disabled, isWishlistStyle) {{
      var S = getState();
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'btnv6_blue_hoverfade btn_medium queue_btn_inactive';
      b.setAttribute('data-assella-action', tag || ASSELLA_ADD_TAG);
      b.setAttribute('role', 'button');
      b.tabIndex = 0;
      var tip = S.tooltip || 'Add game to at0-m library';
      b.title = tip;
      b.setAttribute('aria-label', tip);

      var span = document.createElement('span');
      span.textContent = text;
      span.style.cssText = isWishlistStyle
        ? 'display:flex;align-items:center;justify-content:center;width:100%;height:100%;box-sizing:border-box;padding:0 16px;background:transparent;color:' + TEXT_COLOR + ';border-radius:2px;font-family:"Motiva Sans",Arial,sans-serif;font-size:14px;font-weight:500;white-space:nowrap;'
        : 'display:block;background:transparent;color:' + TEXT_COLOR + ';border-radius:2px;font-family:"Motiva Sans",Arial,sans-serif;font-size:15px;line-height:30px;padding:0 15px;box-sizing:border-box;white-space:nowrap;text-align:center;';

      b.style.cssText = isWishlistStyle
        ? 'width:100%;height:36px;display:flex;align-items:center;justify-content:center;background:' + BASE_BLUE_BG + ';border:none;border-radius:2px;padding:1px;box-sizing:border-box;cursor:' + (disabled ? 'default;' : 'pointer;') + 'opacity:' + (disabled ? '0.7;' : '1;') + 'text-decoration:none;'
        : 'display:inline-block;background:' + BASE_BLUE_BG + ';border:none;border-radius:2px;padding:1px;box-sizing:border-box;cursor:' + (disabled ? 'default;' : 'pointer;') + 'opacity:' + (disabled ? '0.7;' : '1;') + 'text-decoration:none;';

      b.appendChild(span);
      b.onclick = function(e) {{
        e.stopPropagation();
        e.preventDefault();
        if (b.disabled) return;
        var cur = getState();
        span.textContent = cur.clickLabel || 'Adding...';
        b.style.opacity = '0.7';
        b.disabled = true;
        console.log(cur.actionTag + cur.appId);
      }};
      b.onmouseenter = function() {{ if (!b.disabled) {{ b.style.background = BASE_BLUE_HOVER_BG; span.style.color = TEXT_HOVER_COLOR; }} }};
      b.onmouseleave = function() {{ if (!b.disabled) {{ b.style.background = BASE_BLUE_BG; span.style.color = TEXT_COLOR; }} }};
      if (disabled) {{
        b.disabled = true;
      }}
      return b;
    }}

    function findExisting() {{
      var all = document.querySelectorAll('#assella-purchase-slot, [data-assella-appid]');
      for (var i = 1; i < all.length; i++) all[i].remove();
      return all[0] || null;
    }}

    function updateExisting(existing) {{
      if (!existing) return false;
      var S = getState();
      if (existing.getAttribute('data-assella-appid') !== S.appId) return false;
      var btn = existing.querySelector('button[data-assella-action]');
      if (btn) {{
        btn.setAttribute('data-assella-action', S.actionTag);
        var span = btn.querySelector('span');
        if (span) span.textContent = S.label;
        else btn.textContent = S.label;
        btn.title = S.tooltip || '';
        btn.style.opacity = S.locked ? '0.7' : '1';
        btn.style.cursor = S.locked ? 'default' : 'pointer';
        btn.disabled = !!S.locked;
      }}
      return true;
    }}

    function createWrapper(isWishlistStyle) {{
      var S = getState();
      var w = document.createElement('div');
      w.id = 'assella-purchase-slot';
      w.setAttribute('data-assella-appid', S.appId);
      if (isWishlistStyle) {{
        w.style.cssText = 'width:100%;grid-column:1 / -1;display:flex;flex-direction:column;gap:4px;box-sizing:border-box;';
      }} else {{
        w.className = 'queue_control_button queue_btn_assella';
        w.style.cssText = 'flex-grow:0;display:inline-block;margin-right:4px;';
      }}
      w.appendChild(makeButton(S.label, S.actionTag, S.clickLabel, S.locked, isWishlistStyle));
      return w;
    }}

    function injectNearWishlist() {{
      var q = document.getElementById('queueActionsCtn');
      if (!q || q.offsetHeight === 0) return false;
      var w = createWrapper(false);
      var follow = document.getElementById('add_to_wishlist_area') || q.firstElementChild;
      if (follow && follow.parentElement === q) q.insertBefore(w, follow.nextSibling);
      else q.appendChild(w);
      return true;
    }}

    function injectReactPurchaseRow() {{
      var ft = document.getElementById('FeatureTarget_purchase-options');
      if (!ft || ft.offsetHeight === 0) return false;
      var target = ft.querySelector('.StoreSalePriceWidgetContainer, [class*="StoreSalePriceWidgetContainer"], button[title*="Cart" i], button[aria-label*="cart" i]');
      if (!target || !target.parentElement) return false;
      target.parentElement.insertBefore(createWrapper(false), target);
      return true;
    }}

    function injectOldSteamAction() {{
      var area = document.querySelector('.game_purchase_action');
      if (!area || area.offsetHeight === 0) return false;
      var w = createWrapper(false);
      if (area.firstChild) area.insertBefore(w, area.firstChild);
      else area.appendChild(w);
      return true;
    }}

    function injectBigPictureInterest() {{
      var interest = document.getElementById('FeatureTarget_interest-buttons');
      if (!interest || interest.offsetHeight === 0) return false;
      interest.appendChild(createWrapper(true));
      return true;
    }}

    function injectOtherSiteInfo() {{
      var headerRow = document.querySelector('.apphub_OtherSiteInfo');
      if (!headerRow || headerRow.offsetHeight === 0) return false;
      headerRow.appendChild(createWrapper(false));
      return true;
    }}

    function hasForeignUranWrapper() {{
      var u = document.getElementById('Uran-btns');
      return !!(u && !u.hasAttribute('data-assella-appid'));
    }}

    function removeAssellaWrappers() {{
      var s = document.querySelectorAll('#assella-purchase-slot, [data-assella-appid]');
      for (var i = 0; i < s.length; i++) s[i].remove();
    }}

    function injectFromState() {{
      var S = getState();
      if (!S.appId) return;
      if (hasForeignUranWrapper()) {{
        removeAssellaWrappers();
        return;
      }}
      var existing = findExisting();
      if (existing) {{
        if (updateExisting(existing)) return;
        existing.remove();
      }}
      if (injectNearWishlist()) return;
      if (injectReactPurchaseRow()) return;
      if (injectOldSteamAction()) return;
      if (injectBigPictureInterest()) return;
      if (injectOtherSiteInfo()) return;
    }}

    window.__assellaInjectFromState = injectFromState;
    if (!window.__assellaObserverInstalled) {{
      var observeRoot = document.documentElement || document.body;
      if (observeRoot) {{
        window.__assellaObserverInstalled = true;
        var mo = new MutationObserver(function() {{
          if (!window.__assellaStoreState || !window.__assellaStoreState.appId) return;
          if (hasForeignUranWrapper()) {{
            removeAssellaWrappers();
            return;
          }}
          var cur = findExisting();
          if (!cur) window.__assellaInjectFromState();
          else updateExisting(cur);
        }});
        mo.observe(observeRoot, {{ childList: true, subtree: true }});
      }}
    }}
    injectFromState();
  }} catch(err) {{
    try {{ console.log('ASSELLA-STORE: error ' + err); }} catch(e){{}}
  }}
}})();"""


class _CdpWebSocket:
    """Minimal asyncio WebSocket client built on wsproto (no aiohttp dependency)."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        conn: Any,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._conn = conn
        self._closed = False
        self._recv_buffer: list[str] = []
        self._pending_messages: list[str] = []

    @property
    def closed(self) -> bool:
        return self._closed or self._writer.is_closing()

    @classmethod
    async def connect(cls, ws_url: str, timeout: float = _CONNECT_TIMEOUT_SEC) -> "_CdpWebSocket":
        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, RejectConnection, Request

        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise ValueError(f"Unsupported CDP WebSocket URL: {ws_url}")
        host = parsed.hostname
        port = parsed.port or 80
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        host_header = f"{host}:{port}" if parsed.port else host

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        conn = WSConnection(ConnectionType.CLIENT)
        try:
            writer.write(conn.send(Request(host=host_header, target=target)))
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            while True:
                chunk = await asyncio.wait_for(reader.read(65536), timeout=timeout)
                if not chunk:
                    raise ConnectionError("EOF during CDP WebSocket handshake")
                conn.receive_data(chunk)
                ws: Optional[_CdpWebSocket] = None
                for event in conn.events():
                    if isinstance(event, AcceptConnection):
                        ws = cls(reader, writer, conn)
                    elif isinstance(event, RejectConnection):
                        raise ConnectionError(f"CDP WebSocket rejected: HTTP {event.status_code}")
                    elif ws is not None:
                        await ws._handle_ws_event(event)
                if ws is not None:
                    return ws
        except Exception:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError as close_err:
                logger.debug("[CefStoreInjector] handshake cleanup error: %s", close_err)
            raise

    async def _handle_ws_event(self, event: Any) -> None:
        from wsproto.events import CloseConnection, Ping, TextMessage

        if isinstance(event, TextMessage):
            self._recv_buffer.append(event.data)
            if event.message_finished:
                full = "".join(self._recv_buffer)
                self._recv_buffer.clear()
                self._pending_messages.append(full)
        elif isinstance(event, Ping):
            if not self.closed:
                self._writer.write(self._conn.send(event.response()))
                await self._writer.drain()
        elif isinstance(event, CloseConnection):
            self._closed = True

    async def send_text(self, text: str) -> None:
        from wsproto.events import TextMessage

        if self.closed:
            raise ConnectionError("CDP WebSocket is closed")
        self._writer.write(self._conn.send(TextMessage(data=text)))
        await self._writer.drain()

    async def recv_text(self) -> Optional[str]:
        while True:
            if self._pending_messages:
                return self._pending_messages.pop(0)
            if self.closed:
                return None

            chunk = await self._reader.read(65536)
            if not chunk:
                self._closed = True
                return None
            self._conn.receive_data(chunk)
            for event in self._conn.events():
                await self._handle_ws_event(event)

    async def close(self) -> None:
        from wsproto.events import CloseConnection

        if self._closed:
            return
        self._closed = True
        try:
            if not self._writer.is_closing():
                self._writer.write(self._conn.send(CloseConnection(code=1000)))
                await asyncio.wait_for(self._writer.drain(), timeout=1.0)
        except Exception as e:
            logger.debug("[CefStoreInjector] close frame skipped: %s", e)
        finally:
            try:
                self._writer.close()
                await asyncio.wait_for(self._writer.wait_closed(), timeout=1.0)
            except Exception as e:
                logger.debug("[CefStoreInjector] writer wait_closed skipped: %s", e)


@dataclass
class _TargetSession:
    """Per-target CDP connection state."""

    ws_url: str
    ws: Any
    current_url: str = ""
    current_appid: str = ""
    injected_appid: Optional[str] = None
    top_frame_id: Optional[str] = None
    ready_probe_id: Optional[int] = None
    frame_tree_probe_id: Optional[int] = None
    navigated: bool = False
    msg_id: int = 0
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_cdp(self, method: str, params: Optional[Dict[str, Any]] = None) -> Optional[int]:
        if self.ws is None or self.ws.closed:
            return None
        async with self._send_lock:
            self.msg_id += 1
            cmd_id = self.msg_id
            payload: Dict[str, Any] = {"id": cmd_id, "method": method}
            if params:
                payload["params"] = params
            await self.ws.send_text(json.dumps(payload))
            return cmd_id

    async def probe_ready(self) -> None:
        self.ready_probe_id = await self.send_cdp(
            "Runtime.evaluate",
            {"expression": "document.readyState", "returnByValue": True},
        )


class CefStoreInjector:
    """Background asyncio worker that attaches to all Steam CEF Store tabs."""

    def __init__(
        self,
        ws_connector: Optional[Callable[[str], Awaitable[Any]]] = None,
    ) -> None:
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._pending: Set[str] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._sessions: Dict[str, _TargetSession] = {}
        self._target_tasks: Dict[str, asyncio.Task[None]] = {}
        self._ws_connector = ws_connector or _CdpWebSocket.connect

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_thread, name="CefStoreInjector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop polling and remove the injected button before closing sessions."""
        self._stop_event.set()
        if self._loop and not self._loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._shutdown_targets(remove_buttons=True), self._loop
                )
            except Exception as e:
                logger.debug("[CefStoreInjector] stop cleanup skipped: %s", e)

    async def _shutdown_targets(self, remove_buttons: bool = False) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        if remove_buttons:
            for session in sessions:
                try:
                    await self._remove(session)
                except Exception as e:
                    logger.debug("[CefStoreInjector] session DOM cleanup skipped: %s", e)
        tasks = list(self._target_tasks.values())
        self._target_tasks.clear()
        for task in tasks:
            task.cancel()
        for session in sessions:
            try:
                await session.ws.close()
            except Exception as e:
                logger.debug("[CefStoreInjector] session close skipped: %s", e)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._main_loop())
        except Exception as e:
            logger.warning("[CefStoreInjector] loop exited unexpectedly: %s", e, exc_info=True)

    def _should_run(self) -> bool:
        from utils import store_patch
        from utils.settings import get_settings

        if not get_settings().value("at0m_enabled", False, type=bool):
            return False
        if not store_patch.is_enabled():
            return False
        if store_patch.is_uran_managing_store():
            return False
        return True

    def _is_app_added(self, appid: str) -> bool:
        try:
            from utils.plugin_games import load_plugin_library

            return str(appid) in load_plugin_library()
        except Exception as e:
            logger.debug("[CefStoreInjector] load_plugin_library failed: %s", e)
            return False

    async def _inject(
        self,
        session: _TargetSession,
        appid: str,
        label_override: Optional[str] = None,
        locked_override: Optional[bool] = None,
    ) -> None:
        if not appid or session.current_appid != appid:
            return
        added = self._is_app_added(appid)
        pending = appid in self._pending
        if label_override is not None:
            label = label_override
        elif pending:
            label = "Adding..."
        elif added:
            label = "In at0-m Library"
        else:
            label = "Add to at0-m"

        locked = locked_override if locked_override is not None else (pending or added)
        action_tag = _ASSELLA_REFETCH_TAG if added else _ASSELLA_ADD_TAG
        tooltip = "Already in at0-m library" if added else "Add game to at0-m library"

        state_js = (
            "(function(){try{"
            "var S=window.__assellaStoreState;if(!S){S={};window.__assellaStoreState=S;}"
            f"S.appId={json.dumps(appid)};"
            f"S.label={json.dumps(label)};"
            f"S.tooltip={json.dumps(tooltip)};"
            f"S.actionTag={json.dumps(action_tag)};"
            "S.clickLabel='Adding...';"
            f"S.locked={json.dumps(bool(locked))};"
            "}catch(e){}})();"
        )
        await session.send_cdp("Runtime.evaluate", {"expression": state_js})
        await session.send_cdp("Runtime.evaluate", {"expression": _build_inject_script()})
        if session.current_appid == appid:
            session.injected_appid = appid

    async def _remove(self, session: _TargetSession) -> None:
        session.injected_appid = None
        expr = (
            "(function(){try{"
            "if(window.__assellaStoreState){"
            "window.__assellaStoreState.appId='';"
            "window.__assellaStoreState.label='';"
            "}"
            "var s=document.querySelectorAll('#assella-purchase-slot, [data-assella-appid]');"
            "for(var i=0;i<s.length;i++){s[i].remove();}"
            "}catch(e){}})();"
        )
        await session.send_cdp("Runtime.evaluate", {"expression": expr})

    async def _sync_session(self, session: _TargetSession) -> None:
        appid = session.current_appid
        if not appid:
            await self._remove(session)
            return
        await self._inject(session, appid)

    def _register_game_sync(self, appid: str) -> bool:
        """Download Hubcap bundle and hand off to AT0-M on a worker thread."""
        try:
            from core.morrenus_api import download_manifest
            from core.native_steam.native_steam_handoff import perform_steam_handoff

            zip_path, err = download_manifest(appid)
            if not zip_path:
                logger.warning("[CefStoreInjector] Manifest download failed for %s: %s", appid, err)
                return False
            ok, msg = perform_steam_handoff({"appid": str(appid)}, auto_install=False)
            if not ok:
                logger.warning("[CefStoreInjector] Steam handoff failed for %s: %s", appid, msg)
            return bool(ok)
        except Exception as e:
            logger.error("[CefStoreInjector] Failed to add %s: %s", appid, e, exc_info=True)
            return False

    async def _broadcast_appid_state(
        self,
        appid: str,
        label_override: Optional[str] = None,
        locked_override: Optional[bool] = None,
    ) -> None:
        for session in list(self._sessions.values()):
            if session.current_appid == appid and not session.ws.closed:
                try:
                    await self._inject(
                        session,
                        appid,
                        label_override=label_override,
                        locked_override=locked_override,
                    )
                except Exception as e:
                    logger.debug("[CefStoreInjector] Broadcast update failed for %s: %s", appid, e)

    async def _handle_add_click(self, appid: str) -> None:
        if appid in self._pending:
            return
        self._pending.add(appid)
        await self._broadcast_appid_state(appid, label_override="Adding...", locked_override=True)
        try:
            ok = await asyncio.to_thread(self._register_game_sync, appid)
        finally:
            self._pending.discard(appid)
        if ok:
            await self._broadcast_appid_state(
                appid,
                label_override="In at0-m Library",
                locked_override=True,
            )
        else:
            await self._broadcast_appid_state(
                appid,
                label_override="Failed — Retry",
                locked_override=False,
            )

    async def _handle_cdp_message(self, session: _TargetSession, raw_message: str) -> None:
        try:
            data = json.loads(raw_message)
        except ValueError as e:
            logger.warning("[CefStoreInjector] Ignoring non-JSON CDP message: %s", e)
            return
        if not isinstance(data, dict):
            return

        msg_id = data.get("id")
        if msg_id is not None:
            if session.frame_tree_probe_id is not None and msg_id == session.frame_tree_probe_id:
                session.frame_tree_probe_id = None
                frame = ((data.get("result") or {}).get("frameTree") or {}).get("frame") or {}
                if frame.get("id") and not session.top_frame_id:
                    session.top_frame_id = str(frame["id"])
                frame_url = str(frame.get("url") or "")
                if frame_url and not session.navigated:
                    session.current_url = frame_url
                    new_appid = _extract_appid(frame_url)
                    if new_appid != session.current_appid:
                        session.current_appid = new_appid
                        session.injected_appid = None
                        session.ready_probe_id = None
                        if not new_appid:
                            await self._remove(session)
                        else:
                            await session.probe_ready()
                return

            if session.ready_probe_id is not None and msg_id == session.ready_probe_id:
                session.ready_probe_id = None
                ready_val = ((data.get("result") or {}).get("result") or {}).get("value")
                if ready_val in ("interactive", "complete"):
                    await self._sync_session(session)
                return
            return

        method = data.get("method")
        params = data.get("params") or {}

        if method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if frame.get("parentId"):
                return
            session.navigated = True
            if frame.get("id"):
                session.top_frame_id = str(frame["id"])
            nav_url = str(frame.get("url") or "")
            session.current_url = nav_url
            new_appid = _extract_appid(nav_url)
            session.current_appid = new_appid
            session.injected_appid = None
            session.ready_probe_id = None
            if not new_appid:
                await self._remove(session)
            else:
                await session.probe_ready()
            return

        if method == "Page.navigatedWithinDocument":
            frame_id = params.get("frameId")
            if session.top_frame_id and frame_id and str(frame_id) != session.top_frame_id:
                return
            session.navigated = True
            nav_url = str(params.get("url") or "")
            session.current_url = nav_url
            new_appid = _extract_appid(nav_url)
            session.current_appid = new_appid
            session.injected_appid = None
            session.ready_probe_id = None
            if not new_appid:
                await self._remove(session)
            else:
                await self._sync_session(session)
            return

        if method == "Runtime.executionContextCreated":
            ctx = params.get("context") or {}
            aux = ctx.get("auxData") or {}
            if aux.get("isDefault") is False:
                return
            ctx_frame_id = aux.get("frameId")
            if session.top_frame_id and ctx_frame_id and str(ctx_frame_id) != session.top_frame_id:
                return
            session.injected_appid = None
            session.ready_probe_id = None
            if session.current_appid:
                await session.probe_ready()
            return

        if method == "Runtime.executionContextsCleared":
            session.injected_appid = None
            session.ready_probe_id = None
            return

        if method in ("Page.domContentEventFired", "Page.loadEventFired"):
            if session.current_appid:
                if session.injected_appid != session.current_appid:
                    await self._sync_session(session)
            else:
                await self._remove(session)
            return

        if method == "Runtime.consoleAPICalled":
            args = params.get("args") or []
            for arg in args:
                val = arg.get("value") if isinstance(arg, dict) and arg.get("type") == "string" else ""
                if isinstance(val, str) and val.startswith(_ASSELLA_ADD_TAG):
                    clicked_id = val[len(_ASSELLA_ADD_TAG):].strip()
                    if clicked_id.isdigit():
                        asyncio.create_task(self._handle_add_click(clicked_id))

    async def _run_target(self, ws_url: str, initial_url: str) -> None:
        ws = None
        try:
            ws = await self._ws_connector(ws_url)
            session = _TargetSession(
                ws_url=ws_url,
                ws=ws,
                current_url=initial_url,
                current_appid=_extract_appid(initial_url),
            )
            self._sessions[ws_url] = session

            await session.send_cdp("Page.enable")
            await session.send_cdp("Runtime.enable")
            session.frame_tree_probe_id = await session.send_cdp("Page.getFrameTree")
            if session.current_appid:
                await session.probe_ready()

            while not self._stop_event.is_set() and self._should_run():
                raw = await ws.recv_text()
                if raw is None:
                    break
                await self._handle_cdp_message(session, raw)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("[CefStoreInjector] Target session ended (%s): %s", ws_url, e)
        finally:
            self._sessions.pop(ws_url, None)
            if ws is not None:
                try:
                    await ws.close()
                except Exception as e:
                    logger.debug("[CefStoreInjector] Target ws close skipped: %s", e)

    async def _reconcile_targets(self) -> None:
        from utils import store_patch

        for url, task in list(self._target_tasks.items()):
            if task.done():
                self._target_tasks.pop(url, None)
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        logger.debug("[CefStoreInjector] Target task failed (%s): %s", url, exc)

        if not self._should_run():
            await self._shutdown_targets()
            return

        targets = await asyncio.to_thread(store_patch.cef_targets, 0.45)
        active: Dict[str, str] = {}
        for target in targets:
            ws_url = str(target.get("webSocketDebuggerUrl") or "")
            if ws_url:
                active[ws_url] = str(target.get("url") or "")

        stale_urls = [url for url in self._target_tasks if url not in active]
        for url in stale_urls:
            task = self._target_tasks.pop(url, None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError as cancel_err:
                    logger.debug("[CefStoreInjector] Pruned stale target %s: %s", url, cancel_err)

        for ws_url, target_url in active.items():
            existing = self._target_tasks.get(ws_url)
            if existing is None or existing.done():
                self._target_tasks[ws_url] = asyncio.create_task(
                    self._run_target(ws_url, target_url)
                )

    async def _main_loop(self) -> None:
        self._loop = asyncio.get_running_loop()
        try:
            while not self._stop_event.is_set():
                await self._reconcile_targets()
                await asyncio.sleep(_POLL_INTERVAL_SEC)
        finally:
            await self._shutdown_targets()


_injector_instance: Optional[CefStoreInjector] = None


def get_cef_injector() -> CefStoreInjector:
    global _injector_instance
    if _injector_instance is None:
        _injector_instance = CefStoreInjector()
    return _injector_instance
