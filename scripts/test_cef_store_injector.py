#!/usr/bin/env python3
"""Hermetic tests for store_patch and multi-target CefStoreInjector.

Run with:
    PYTHONPATH=src QT_QPA_PLATFORM=offscreen XDG_RUNTIME_DIR=/tmp python3 scripts/test_cef_store_injector.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

_failures = 0


def check(condition: bool, label: str) -> None:
    global _failures
    print(("  PASS  " if condition else "  FAIL  ") + label)
    if not condition:
        _failures += 1


class _FakeWebSocket:
    """In-memory CDP WebSocket transport for testing CefStoreInjector."""

    def __init__(self) -> None:
        self.closed = False
        self.sent: List[Dict[str, Any]] = []
        self._incoming: asyncio.Queue[Optional[str]] = asyncio.Queue()

    async def send_text(self, text: str) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(json.loads(text))

    async def recv_text(self) -> Optional[str]:
        if self.closed:
            return None
        return await self._incoming.get()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self._incoming.put(None)

    def push_message(self, payload: Dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    def eval_expressions(self) -> List[str]:
        out: List[str] = []
        for msg in self.sent:
            if msg.get("method") == "Runtime.evaluate":
                out.append(str((msg.get("params") or {}).get("expression", "")))
        return out

    def last_id_for(self, method: str, expr_substr: str = "") -> Optional[int]:
        for msg in reversed(self.sent):
            if msg.get("method") != method:
                continue
            if expr_substr:
                expr = str((msg.get("params") or {}).get("expression", ""))
                if expr_substr not in expr:
                    continue
            return msg.get("id")
        return None


def test_store_patch_urls_and_targets() -> None:
    import requests
    from utils import store_patch

    print("=== store_patch URL & target discovery ===")
    check(store_patch.is_store_url("https://store.steampowered.com/app/620/Portal_2/"), "accepts store app URL")
    check(store_patch.is_store_url("https://store.steampowered.com/"), "accepts store root URL")
    check(
        not store_patch.is_store_url("https://store.steampowered.com.evil.example/app/620/"),
        "rejects spoofing subdomain host",
    )
    check(
        not store_patch.is_store_url("https://attacker.example/?ref=store.steampowered.com"),
        "rejects store host in query string",
    )
    check(
        not store_patch.is_store_url("https://store.steampowered.com/marketingmessages/list"),
        "excludes marketingmessages popup",
    )
    check(
        not store_patch.is_store_url("https://store.steampowered.com/marketingmessages/list/123"),
        "excludes marketingmessages subpaths",
    )

    class _Resp:
        def __init__(self, code: int, payload: Any) -> None:
            self.status_code = code
            self._payload = payload

        def json(self) -> Any:
            return self._payload

    calls: List[str] = []
    real_get = requests.get

    def fake_get(url: str, timeout: float = 0.45):
        calls.append(url)
        if ":8080/" in url:
            raise OSError("connection refused")
        if ":8081/" in url:
            return _Resp(
                200,
                [
                    {"url": "https://store.steampowered.com/app/620/", "webSocketDebuggerUrl": "ws://127.0.0.1:8081/page/1"},
                    {"url": "https://store.steampowered.com/marketingmessages/list", "webSocketDebuggerUrl": "ws://127.0.0.1:8081/page/2"},
                    {"url": "https://store.steampowered.com/app/570/", "webSocketDebuggerUrl": "ws://127.0.0.1:8081/page/3"},
                    {"url": "https://store.steampowered.com.evil.example/app/999/", "webSocketDebuggerUrl": "ws://127.0.0.1:8081/page/4"},
                ],
            )
        return _Resp(
            200,
            [{"url": "https://store.steampowered.com/app/440/", "webSocketDebuggerUrl": "ws://127.0.0.1:8082/page/5"}],
        )

    requests.get = fake_get
    try:
        targets = store_patch.cef_targets(timeout=0.1)
        check(len(targets) == 2, f"cef_targets returns both eligible Store targets (got {len(targets)})")
        check(
            [t["webSocketDebuggerUrl"] for t in targets]
            == ["ws://127.0.0.1:8081/page/1", "ws://127.0.0.1:8081/page/3"],
            "cef_targets stops at first responding port (8081) and filters hosts/popups",
        )
        check(
            not any(":8082/" in c for c in calls),
            "cef_targets does not probe 8082 once 8081 answered",
        )
        status = store_patch.cef_status(timeout=0.1)
        check(status["available"] is True and status["port"] == 8081, "cef_status preserves port")
        check(status["store_tab"] is True and status["targets"] == 4, "cef_status preserves legacy shape")
    finally:
        requests.get = real_get


def test_multi_root_sentinel_and_describe() -> None:
    from utils import store_patch

    print("=== multi-root sentinel & pipe-mode diagnosis ===")
    with tempfile.TemporaryDirectory(prefix="assella_sentinel_") as td:
        home = Path(td)
        root_local = home / ".local" / "share" / "Steam"
        root_local.mkdir(parents=True)
        (home / ".steam").mkdir(parents=True)
        root_symlink = home / ".steam" / "steam"
        root_symlink.symlink_to(root_local)
        root_deb = home / ".steam" / "debian-installation"
        root_deb.mkdir(parents=True)

        real_home = Path.home
        Path.home = staticmethod(lambda: home)  # type: ignore[method-assign]
        try:
            import core.steam_helpers as steam_helpers

            real_get_steam_env = steam_helpers.get_steam_env

            class _FakeEnv:
                steam_path = str(root_local)

            steam_helpers.get_steam_env = lambda: _FakeEnv()
            try:
                paths = store_patch.get_all_cef_sentinel_paths()
                check(len(paths) == 2, f"deduplicates symlinked Steam roots (got {len(paths)})")
                check(not store_patch.is_cef_sentinel_present(), "sentinel initially absent")

                real_read = store_patch._read
                store_patch._read = lambda: {}
                try:
                    check(not store_patch.is_enabled(), "store button defaults off without an explicit setting")
                finally:
                    store_patch._read = real_read

                from utils import companions

                real_uran_info = companions.uran_info
                real_decky = store_patch.is_decky_running
                try:
                    companions.uran_info = lambda: {"installed": False, "settings": {}}
                    store_patch._read = lambda: {}
                    state = store_patch.resolve_store_button_state()
                    check(not state["enabled"] and state["owner"] == "none",
                          "no Uran and no setting leaves the Store button off")

                    store_patch._read = lambda: {store_patch.SETTING_KEY: True}
                    state = store_patch.resolve_store_button_state()
                    check(state["enabled"] and state["owner"] == "assella",
                          "ASSella owns the shared toggle when Uran is absent")

                    companions.uran_info = lambda: {
                        "installed": True,
                        "settings": {store_patch.SETTING_KEY: True},
                    }
                    store_patch.is_decky_running = lambda: False
                    state = store_patch.resolve_store_button_state()
                    check(state["enabled"] and state["owner"] == "assella",
                          "ASSella covers Uran's enabled setting when Decky is down")

                    store_patch.is_decky_running = lambda: True
                    state = store_patch.resolve_store_button_state()
                    check(state["enabled"] and state["owner"] == "uran",
                          "Uran owns the Store button while Decky is running")

                    companions.uran_info = lambda: {
                        "installed": True,
                        "settings": {store_patch.SETTING_KEY: False},
                    }
                    state = store_patch.resolve_store_button_state()
                    check(not state["enabled"] and state["owner"] == "none",
                          "Uran's explicit off wins while Decky is running")
                finally:
                    companions.uran_info = real_uran_info
                    store_patch.is_decky_running = real_decky
                    store_patch._read = real_read

                # Presence in non-canonical root alone still counts as present
                (root_deb / store_patch.CEF_SENTINEL_FILENAME).touch()
                check(
                    store_patch.is_cef_sentinel_present(),
                    "is_cef_sentinel_present checks all existing roots",
                )

                ok, msg = store_patch.set_cef_sentinel_enabled(True)
                check(ok and "Restart Steam" in msg, "enable succeeds with restart guidance")
                check(
                    (root_local / store_patch.CEF_SENTINEL_FILENAME).exists()
                    and (root_deb / store_patch.CEF_SENTINEL_FILENAME).exists(),
                    "enable creates sentinel in all distinct roots",
                )

                ok_off, _ = store_patch.set_cef_sentinel_enabled(False)
                check(ok_off, "disable succeeds")
                check(not store_patch.is_cef_sentinel_present(), "disable removes sentinel from all roots")
            finally:
                steam_helpers.get_steam_env = real_get_steam_env
        finally:
            Path.home = real_home  # type: ignore[method-assign]

    # Pipe mode diagnostic
    real_is_enabled = store_patch.is_enabled
    store_patch.is_enabled = lambda: True
    try:
        text, sev = store_patch.describe(
            at0m_enabled=True,
            cef={"available": False},
            uran_active=False,
            sentinel_present=True,
            pipe_mode=True,
            enabled=True,
        )
        check(sev == "warn" and "--remote-debugging-pipe" in text, "describe reports pipe mode conflict")
    finally:
        store_patch.is_enabled = real_is_enabled


async def _run_async_injector_tests() -> None:
    from utils import cef_store_injector, store_patch
    import utils.plugin_games as plugin_games

    print("=== CefStoreInjector multi-target, readiness & removal ===")
    ws_map: Dict[str, _FakeWebSocket] = {}

    async def fake_connect(ws_url: str) -> _FakeWebSocket:
        ws = _FakeWebSocket()
        ws_map[ws_url] = ws
        return ws

    injector = cef_store_injector.CefStoreInjector(ws_connector=fake_connect)
    injector._should_run = lambda: True  # type: ignore[method-assign]

    added_apps: Set[str] = set()
    real_load_lib = plugin_games.load_plugin_library
    plugin_games.load_plugin_library = lambda: {aid: {} for aid in added_apps}
    real_cef_targets = store_patch.cef_targets

    current_targets = [
        {"url": "https://store.steampowered.com/app/620/", "webSocketDebuggerUrl": "ws://127.0.0.1:8080/page/1"},
        {"url": "https://store.steampowered.com/app/620/", "webSocketDebuggerUrl": "ws://127.0.0.1:8080/page/2"},
    ]
    store_patch.cef_targets = lambda timeout=0.45: list(current_targets)

    def fake_register(appid: str) -> bool:
        added_apps.add(str(appid))
        return True

    injector._register_game_sync = fake_register  # type: ignore[method-assign]

    try:
        await injector._reconcile_targets()
        await asyncio.sleep(0.05)

        check(len(injector._target_tasks) == 2, "attaches tasks for both simultaneous Store targets")
        ws1 = ws_map["ws://127.0.0.1:8080/page/1"]
        ws2 = ws_map["ws://127.0.0.1:8080/page/2"]

        # Re-reconcile with same targets must NOT spawn duplicate tasks
        t1_orig = injector._target_tasks["ws://127.0.0.1:8080/page/1"]
        await injector._reconcile_targets()
        check(
            injector._target_tasks["ws://127.0.0.1:8080/page/1"] is t1_orig,
            "does not spawn duplicate task for already-active target",
        )

        # Complete readyState probe on both tabs -> both inject 620
        for ws in (ws1, ws2):
            probe_id = ws.last_id_for("Runtime.evaluate", "document.readyState")
            check(probe_id is not None, "probes document.readyState on attach")
            ws.push_message({"id": probe_id, "result": {"result": {"value": "complete"}}})
        await asyncio.sleep(0.05)

        check(
            any("620" in e and "Add to at0-m" in e for e in ws1.eval_expressions()),
            "tab 1 injected Add to at0-m for 620",
        )
        check(
            any("620" in e and "Add to at0-m" in e for e in ws2.eval_expressions()),
            "tab 2 injected Add to at0-m for 620",
        )

        # Click Add on tab 1 -> both tabs get updated to In at0-m Library
        ws1.push_message({
            "method": "Runtime.consoleAPICalled",
            "params": {"args": [{"type": "string", "value": "ASSELLA_ADD:620"}]},
        })
        await asyncio.sleep(0.08)
        check(
            any("In at0-m Library" in e for e in ws1.eval_expressions()),
            "tab 1 updated to In at0-m Library after click",
        )
        check(
            any("In at0-m Library" in e for e in ws2.eval_expressions()),
            "tab 2 synced to In at0-m Library when tab 1 added same AppID",
        )

        # Stale Page.getFrameTree reply arriving AFTER Page.frameNavigated must NOT revert AppID
        ws1.sent.clear()
        ws1.push_message({
            "method": "Page.frameNavigated",
            "params": {"frame": {"id": "main-frame", "url": "https://store.steampowered.com/app/888/"}},
        })
        await asyncio.sleep(0.02)
        ft_probe_id = injector._sessions["ws://127.0.0.1:8080/page/1"].frame_tree_probe_id
        # Simulate a late Page.getFrameTree response with an older URL (app 620)
        if ft_probe_id is not None:
            ws1.push_message({
                "id": ft_probe_id,
                "result": {"frameTree": {"frame": {"id": "main-frame", "url": "https://store.steampowered.com/app/620/"}}},
            })
            await asyncio.sleep(0.02)
        check(
            injector._sessions["ws://127.0.0.1:8080/page/1"].current_appid == "888",
            "late Page.getFrameTree reply does not overwrite newer navigation AppID",
        )

        # Navigation mid-load on tab 1: navigate to 440 (loading), then before load finishes navigate to 570
        ws1.sent.clear()
        ws1.push_message({
            "method": "Page.frameNavigated",
            "params": {"frame": {"id": "main-frame", "url": "https://store.steampowered.com/app/440/"}},
        })
        await asyncio.sleep(0.02)
        stale_probe_id = ws1.last_id_for("Runtime.evaluate", "document.readyState")
        # Now navigate to 570 before stale probe resolves
        ws1.push_message({
            "method": "Page.frameNavigated",
            "params": {"frame": {"id": "main-frame", "url": "https://store.steampowered.com/app/570/"}},
        })
        await asyncio.sleep(0.02)
        # Deliver late response for stale 440 probe
        ws1.push_message({"id": stale_probe_id, "result": {"result": {"value": "complete"}}})
        await asyncio.sleep(0.03)
        check(
            not any('"440"' in e for e in ws1.eval_expressions()),
            "stale readyState reply does not inject superseded AppID 440",
        )
        # Now fire loadEventFired -> must inject 570, not 440
        ws1.push_message({"method": "Page.loadEventFired", "params": {}})
        await asyncio.sleep(0.03)
        check(
            any('"570"' in e for e in ws1.eval_expressions()),
            "loadEventFired injects current AppID 570 after mid-load navigation",
        )

        # SPA navigation within document to /agecheck/ -> _remove() clears state & leaves #Uran-btns alone
        ws1.sent.clear()
        ws1.push_message({
            "method": "Page.navigatedWithinDocument",
            "params": {"frameId": "main-frame", "url": "https://store.steampowered.com/agecheck/app/570/"},
        })
        await asyncio.sleep(0.03)
        evals = ws1.eval_expressions()
        check(
            any("window.__assellaStoreState.appId=''" in e for e in evals),
            "navigatedWithinDocument to /agecheck/ clears __assellaStoreState.appId",
        )
        check(
            any("[data-assella-appid]" in e and "#Uran-btns" not in e for e in evals),
            "_remove scopes DOM removal to ASSella-owned wrappers (preserves #Uran-btns)",
        )

        # SPA navigation to /app/730/ -> re-injects 730
        ws1.sent.clear()
        ws1.push_message({
            "method": "Page.navigatedWithinDocument",
            "params": {"frameId": "main-frame", "url": "https://store.steampowered.com/app/730/"},
        })
        await asyncio.sleep(0.03)
        check(
            any('"730"' in e for e in ws1.eval_expressions()),
            "navigatedWithinDocument to /app/730/ injects 730",
        )

        # Prune tab 2 when it disappears from cef_targets()
        current_targets = [current_targets[0]]
        await injector._reconcile_targets()
        await asyncio.sleep(0.03)
        check(
            "ws://127.0.0.1:8080/page/2" not in injector._target_tasks and ws2.closed,
            "prunes and closes target removed from /json",
        )
        check(
            "ws://127.0.0.1:8080/page/1" in injector._target_tasks and not ws1.closed,
            "keeps surviving target open",
        )

        ws1.sent.clear()
        await injector._shutdown_targets(remove_buttons=True)
        check(
            any("#assella-purchase-slot" in e and ".remove()" in e for e in ws1.eval_expressions()),
            "shutdown can remove the injected button before closing the socket",
        )
        check(ws1.closed, "shutdown closes remaining target WebSocket")
    finally:
        store_patch.cef_targets = real_cef_targets
        plugin_games.load_plugin_library = real_load_lib

    # Script invariants
    script = cef_store_injector._build_inject_script()
    check("document.documentElement || document.body" in script, "MutationObserver targets documentElement")
    check("FeatureTarget_interest-buttons" in script, "includes Big Picture interest anchor")
    check(".apphub_OtherSiteInfo" in script, "includes Desktop header fallback anchor")
    check(".steamdb-buttons" not in script, "does not include .steamdb-buttons")


async def _run_wsproto_loopback_test() -> None:
    from utils.cef_store_injector import _CdpWebSocket
    from wsproto import ConnectionType, WSConnection
    from wsproto.events import AcceptConnection, CloseConnection, Ping, Request, TextMessage

    print("=== real wsproto loopback handshake & framing ===")

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = WSConnection(ConnectionType.SERVER)
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                conn.receive_data(data)
                for event in conn.events():
                    if isinstance(event, Request):
                        writer.write(conn.send(AcceptConnection()))
                        writer.write(conn.send(Ping(payload=b"hb")))
                        await writer.drain()
                    elif isinstance(event, TextMessage):
                        writer.write(conn.send(TextMessage(data=f"echo:{event.data}")))
                        await writer.drain()
                    elif isinstance(event, CloseConnection):
                        writer.write(conn.send(event.response()))
                        await writer.drain()
                        return
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        ws = await _CdpWebSocket.connect(f"ws://127.0.0.1:{port}/devtools/page/test")
        await ws.send_text('{"id":1,"method":"Page.enable"}')
        reply = await asyncio.wait_for(ws.recv_text(), timeout=2.0)
        check(reply == 'echo:{"id":1,"method":"Page.enable"}', "wsproto client handles ping + text round-trip")
        await ws.close()
        check(ws.closed, "wsproto client closes cleanly")
    finally:
        server.close()
        await server.wait_closed()


def test_js_observer_and_removal() -> None:
    node = shutil.which("node")
    if not node:
        print("=== JS observer/removal test skipped (node not installed) ===")
        return

    from utils import cef_store_injector

    print("=== JS MutationObserver & removal (Node) ===")
    inject_js = cef_store_injector._build_inject_script()
    state_js = (
        "(function(){var S=window.__assellaStoreState={appId:'620',label:'Add to at0-m',"
        "tooltip:'Add game to at0-m library',actionTag:'ASSELLA_ADD:',clickLabel:'Adding...',locked:false};})();"
    )
    remove_js = (
        "(function(){if(window.__assellaStoreState){"
        "window.__assellaStoreState.appId='';window.__assellaStoreState.label='';}"
        "var s=document.querySelectorAll('#assella-purchase-slot, [data-assella-appid]');"
        "for(var i=0;i<s.length;i++){s[i].remove();}})();"
    )

    harness = r"""
const vm = require('vm');
function makeEl(tag, id, cls) {
  const attrs = {};
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    id: id || '',
    className: cls || '',
    style: {},
    offsetHeight: 30,
    parentElement: null,
    children,
    get firstChild() { return children[0] || null; },
    get firstElementChild() { return children[0] || null; },
    get nextSibling() {
      if (!this.parentElement) return null;
      const sibs = this.parentElement.children;
      const idx = sibs.indexOf(this);
      return idx >= 0 && idx + 1 < sibs.length ? sibs[idx + 1] : null;
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    appendChild(child) {
      child.parentElement = this;
      children.push(child);
      return child;
    },
    insertBefore(child, ref) {
      child.parentElement = this;
      const idx = ref ? children.indexOf(ref) : -1;
      if (idx >= 0) children.splice(idx, 0, child);
      else children.push(child);
      return child;
    },
    remove() {
      if (!this.parentElement) return;
      const sibs = this.parentElement.children;
      const idx = sibs.indexOf(this);
      if (idx >= 0) sibs.splice(idx, 1);
      this.parentElement = null;
    },
    querySelectorAll(sel) {
      const parts = sel.split(',').map(s => s.trim()).filter(Boolean);
      const out = [];
      function walk(node) {
        for (const ch of node.children) {
          for (const p of parts) {
            if (p.startsWith('#') && ch.id === p.slice(1)) { out.push(ch); break; }
            if (p.startsWith('.') && ch.className.split(/\s+/).includes(p.slice(1))) { out.push(ch); break; }
            if (p === '[data-assella-appid]' && ch.hasAttribute('data-assella-appid')) { out.push(ch); break; }
            if (p === 'button[data-assella-action]' && ch.tagName === 'BUTTON' && ch.hasAttribute('data-assella-action')) { out.push(ch); break; }
          }
          walk(ch);
        }
      }
      walk(this);
      return out;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    getElementById(id) { return this.querySelector('#' + id); }
  };
  return el;
}

let observerCb = null;
let observedTarget = null;
const docEl = makeEl('html');
const doc = {
  documentElement: docEl,
  body: null, // intentionally null at initial eval time
  createElement(tag) { return makeEl(tag); },
  getElementById(id) { return docEl.getElementById(id); },
  querySelector(sel) { return docEl.querySelector(sel); },
  querySelectorAll(sel) { return docEl.querySelectorAll(sel); },
};
const ctx = {
  window: null,
  document: doc,
  console: { log() {} },
  MutationObserver: class {
    constructor(cb) { observerCb = cb; }
    observe(target) { observedTarget = target; }
  }
};
ctx.window = ctx;
vm.createContext(ctx);

// 1. Evaluate while body is null -> must observe documentElement without throwing
vm.runInContext(process.env.STATE_JS + '\n' + process.env.INJECT_JS, ctx);
if (observedTarget !== docEl) throw new Error('expected observer on documentElement');

// 2. Mount body with #queueActionsCtn, trigger observer
doc.body = makeEl('body');
docEl.appendChild(doc.body);
const queue = makeEl('div', 'queueActionsCtn');
doc.body.appendChild(queue);
observerCb();
if (!queue.querySelector('[data-assella-appid]')) throw new Error('expected button injected into queueActionsCtn');

// 3. Run removal, then fire observer again -> button stays removed
vm.runInContext(process.env.REMOVE_JS, ctx);
observerCb();
if (doc.querySelector('[data-assella-appid]')) throw new Error('button recreated after removal');

// 4. If a foreign #Uran-btns exists (without data-assella-appid), do NOT inject a second button or delete it
const uranBtn = makeEl('div', 'Uran-btns');
doc.body.appendChild(uranBtn);
vm.runInContext(process.env.STATE_JS + '\nwindow.__assellaInjectFromState();', ctx);
observerCb();
if (doc.querySelector('[data-assella-appid]')) throw new Error('injected second button alongside foreign #Uran-btns');
if (!doc.getElementById('Uran-btns')) throw new Error('foreign #Uran-btns was removed');

// 4b. Reverse order: ASSella injects first, then Uran inserts #Uran-btns -> ASSella removes only its own wrapper
uranBtn.remove();
vm.runInContext(process.env.STATE_JS + '\nwindow.__assellaInjectFromState();', ctx);
if (!queue.querySelector('[data-assella-appid]')) throw new Error('expected ASSella button before Uran arrived');
doc.body.appendChild(uranBtn);
observerCb();
if (doc.querySelector('[data-assella-appid]')) throw new Error('ASSella wrapper remained after Uran took over');
if (!doc.getElementById('Uran-btns')) throw new Error('Uran-btns was removed during takeover');

// 5. Verify Big Picture and .apphub_OtherSiteInfo fallbacks when #Uran-btns is absent
uranBtn.remove();
queue.remove();
const bp = makeEl('div', 'FeatureTarget_interest-buttons');
doc.body.appendChild(bp);
vm.runInContext(process.env.STATE_JS + '\nwindow.__assellaInjectFromState();', ctx);
if (!bp.querySelector('[data-assella-appid]')) throw new Error('expected Big Picture fallback injection');

vm.runInContext(process.env.REMOVE_JS, ctx);
bp.remove();
const other = makeEl('div', '', 'apphub_OtherSiteInfo');
doc.body.appendChild(other);
vm.runInContext(process.env.STATE_JS + '\nwindow.__assellaInjectFromState();', ctx);
if (!other.querySelector('[data-assella-appid]')) throw new Error('expected .apphub_OtherSiteInfo fallback injection');
"""

    env = dict(os.environ, STATE_JS=state_js, INJECT_JS=inject_js, REMOVE_JS=remove_js)
    proc = subprocess.run([node, "-e", harness], env=env, capture_output=True, text=True, timeout=10)
    check(
        proc.returncode == 0,
        f"JS observer/removal/fallbacks pass under Node ({proc.stderr.strip() or 'ok'})",
    )


def test_at0m_tab_explicit_toggle_creates_sentinel() -> None:
    from PyQt6.QtWidgets import QApplication, QCheckBox, QFrame, QVBoxLayout, QWidget
    from ui.dialogs.settings_tabs.at0m_tab import _build_store_card
    from ui.dialogs.themed_message_box import ThemedMessageBox
    from utils import store_patch

    print("=== at0m_tab store card sentinel gating ===")
    app = QApplication.instance() or QApplication(["-platform", "offscreen"])
    _ = app

    with tempfile.TemporaryDirectory(prefix="assella_tab_sentinel_") as td:
        home = Path(td)
        steam_dir = home / ".local" / "share" / "Steam"
        steam_dir.mkdir(parents=True)
        cfg_path = home / "config.yaml"
        cfg_path.write_text("General:\n  Plugins: yes\n", encoding="utf-8")

        real_home = Path.home
        real_is_enabled = store_patch.is_enabled
        real_resolve = store_patch.resolve_store_button_state
        real_set_enabled = store_patch.set_enabled
        real_is_uran = store_patch.is_uran_managing_store
        real_cef_status = store_patch.cef_status
        real_pipe = store_patch.is_cef_pipe_mode_active
        real_info = ThemedMessageBox.information

        import core.steam_helpers as steam_helpers
        from utils import cef_store_injector

        real_get_steam_env = steam_helpers.get_steam_env
        real_get_injector = cef_store_injector.get_cef_injector

        class _FakeEnv:
            steam_path = str(steam_dir)

        class _DummyInjector:
            started = False
            stopped = False

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

        dummy_inj = _DummyInjector()
        enabled_state = {"val": False}
        uran_active_state = {"val": False}
        info_calls: List[str] = []

        def fake_resolve():
            on = bool(enabled_state["val"])
            if not on:
                owner = "none"
            elif uran_active_state["val"]:
                owner = "uran"
            else:
                owner = "assella"
            return {
                "enabled": on,
                "owner": owner,
                "source": "uran" if uran_active_state["val"] else "shared",
                "uran_installed": bool(uran_active_state["val"]),
                "decky_running": bool(uran_active_state["val"]),
            }

        Path.home = staticmethod(lambda: home)  # type: ignore[method-assign]
        steam_helpers.get_steam_env = lambda: _FakeEnv()
        store_patch.is_enabled = lambda: enabled_state["val"]
        store_patch.resolve_store_button_state = fake_resolve
        store_patch.set_enabled = lambda v: enabled_state.__setitem__("val", bool(v)) or True
        store_patch.is_uran_managing_store = lambda: False
        store_patch.cef_status = lambda timeout=0.45: {"available": False, "port": None, "store_tab": False, "targets": 0}
        store_patch.is_cef_pipe_mode_active = lambda: False
        ThemedMessageBox.information = staticmethod(lambda *a, **kw: info_calls.append(str(a[-1])))  # type: ignore[method-assign]
        cef_store_injector.get_cef_injector = lambda: dummy_inj

        class _FakeDialog(QWidget):
            def __init__(self) -> None:
                super().__init__()
                self.enable_at0m_checkbox = QCheckBox()
                self.enable_at0m_checkbox.setChecked(True)

            def _create_card_frame(self, title: str):
                frame = QFrame(self)
                vl = QVBoxLayout(frame)
                return frame, vl

        dialog = _FakeDialog()
        layout = QVBoxLayout(dialog)
        try:
            _build_store_card(dialog, layout, cfg_path)
            check(
                not dialog.at0m_store_toggle.isChecked(),
                "store button defaults off for explicit opt-in",
            )
            check(
                not store_patch.is_cef_sentinel_present(),
                "building card with default off does NOT auto-create sentinel",
            )
            dialog.at0m_store_toggle.setChecked(True)
            for probe in list(getattr(dialog, "_at0m_store_probes", [])):
                probe.wait(2000)
            app.processEvents()
            for probe in list(getattr(dialog, "_at0m_store_probes", [])):
                probe.wait(2000)
            app.processEvents()
            check(
                store_patch.is_cef_sentinel_present(),
                "explicitly toggling Store button on creates sentinel via worker",
            )
            check(dummy_inj.started, "explicit toggle starts CefStoreInjector")
            check(any("Restart Steam" in c for c in info_calls),
                  "informs user to restart Steam when CEF port is not open")
            dialog.at0m_store_toggle.setChecked(False)
            app.processEvents()
            for probe in list(getattr(dialog, "_at0m_store_probes", [])):
                try:
                    probe.wait(2000)
                except RuntimeError:
                    pass
            app.processEvents()
            check(dummy_inj.stopped, "turning Store button off stops CefStoreInjector immediately")
            check(any("still enabled" in c for c in info_calls),
                  "warns that CEF debugging remains enabled after hiding the button")

            enabled_state["val"] = True
            uran_active_state["val"] = True
            uran_dialog = _FakeDialog()
            uran_layout = QVBoxLayout(uran_dialog)
            _build_store_card(uran_dialog, uran_layout, cfg_path)
            check(uran_dialog.at0m_store_toggle.isChecked(),
                  "Store toggle reflects Uran's enabled setting")
            check(not uran_dialog.at0m_store_toggle.isEnabled(),
                  "ASSella disables its toggle while Uran owns the button")
            check("Uran" in uran_dialog.at0m_store_toggle.toolTip(),
                  "Store toggle explains that Uran is managing it")
            for probe in list(getattr(uran_dialog, "_at0m_store_probes", [])):
                try:
                    probe.wait(2000)
                except RuntimeError:
                    pass
                app.processEvents()
            uran_dialog.deleteLater()
        finally:
            Path.home = real_home  # type: ignore[method-assign]
            steam_helpers.get_steam_env = real_get_steam_env
            store_patch.is_enabled = real_is_enabled
            store_patch.resolve_store_button_state = real_resolve
            store_patch.set_enabled = real_set_enabled
            store_patch.is_uran_managing_store = real_is_uran
            store_patch.cef_status = real_cef_status
            store_patch.is_cef_pipe_mode_active = real_pipe
            ThemedMessageBox.information = real_info  # type: ignore[method-assign]
            cef_store_injector.get_cef_injector = real_get_injector


def main() -> int:
    test_store_patch_urls_and_targets()
    test_multi_root_sentinel_and_describe()
    asyncio.run(_run_async_injector_tests())
    asyncio.run(_run_wsproto_loopback_test())
    test_js_observer_and_removal()
    test_at0m_tab_explicit_toggle_creates_sentinel()

    print()
    if _failures:
        print(f"FAILED: {_failures} check(s) failed")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
