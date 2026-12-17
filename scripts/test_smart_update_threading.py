#!/usr/bin/env python3
"""Regression checks for Smart Update UI-thread handling and stealth routing.

SmartUpdateTask performs live PICS and manifest generation. It must run off
the GUI thread, its signal callbacks must come back through the main-thread
bridge, a terminal failure must release the duplicate-request guard, and —
when Stealth proxy is enabled — its preparation network legs (PICS, then
manifest generation) must run through the acquired proxy with
``require_proxy=True`` (fail closed, never silently direct), with the owned
proxy manager released exactly once on every terminal path.

Hermetic: HOME is a throwaway directory, endpoints and the proxy resolver
are stubs, no live Steam/network access.

    python3 scripts/test_smart_update_threading.py
"""
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

_TMP_HOME = tempfile.mkdtemp(prefix="smart-update-test-home-")
os.environ["HOME"] = _TMP_HOME
os.environ["XDG_DATA_HOME"] = os.path.join(_TMP_HOME, ".local", "share")
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TMP_HOME, ".config")
os.environ["XDG_CACHE_HOME"] = os.path.join(_TMP_HOME, ".cache")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

SECRET = "SECRET_PROXY_PASS_123"
SECRET_URL = f"socks5h://proxyuser:{SECRET}@127.0.0.1:1080"
PROXY_URL = "socks5h://127.0.0.1:1080"

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return cond


class FakeSettings:
    def __init__(self, enabled):
        self._values = {"enable_stealth_proxy": enabled}
        self.store = {}

    def value(self, key, default=None, type=None):  # noqa: A002 - Qt-shaped API
        return self._values.get(key, default)

    def setValue(self, key, val):
        self.store[key] = val


class FakeManager:
    def __init__(self):
        self.stop_calls = 0
        self.proxy_url = PROXY_URL

    def stop(self):
        self.stop_calls += 1


def _make_manifest_bytes(depot_id: int, manifest_id: int, marker: str = "bin/game.exe") -> bytes:
    def _varint(v: int) -> bytes:
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            out.append(b | 0x80 if v else b)
            if not v:
                return bytes(out)
    mapping = _varint((1 << 3) | 2) + _varint(len(marker.encode())) + marker.encode() + _varint((2 << 3) | 0) + b"\x00"
    payload = _varint((1 << 3) | 2) + _varint(len(mapping)) + mapping
    meta = _varint((1 << 3) | 0) + _varint(int(depot_id)) + _varint((2 << 3) | 0) + _varint(int(manifest_id))
    return (
        b"\xd0\x17\xf6\x71" + len(payload).to_bytes(4, "little") + payload
        + b"\xbe\x12\x48\x1f" + len(meta).to_bytes(4, "little") + meta
        + b"\x17\xb8\x81\x1b\x00\x00\x00\x00"
        + b"\xab\x15\xc4\x32"
    )


class Recorder:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.exc is not None:
            raise self.exc
        if self.result == (b"manifest", None) and len(args) >= 2:
            return (_make_manifest_bytes(int(args[0]), int(args[1])), None)
        return self.result


def _pics(extra_depots=None):
    depots = {"10": {"manifests": {"public": {"gid": "999", "size": "123"}}}}
    if extra_depots:
        depots.update(extra_depots)
    return {"name": "Game", "installdir": "Game", "buildid": "777", "depots": depots}


def _run_case(enabled=True, *, resolve_result=None, resolve_exc=None,
              pics_result=None, pics_exc=None, gen_result=(b"manifest", None),
              depot_keys=None, saved_ids=None, check_result=None,
              ctor_require=None, socks_missing=None):
    import core.tasks.smart_update_task as smart_mod
    from core.tasks.smart_update_task import SmartUpdateTask

    if depot_keys is None:
        depot_keys = {"10": "ab" * 32}

    class FakeDKM:
        def get_depot_keys(self, appid):
            return dict(depot_keys)

        def get_app_token(self, appid):
            return "token"

    settings = FakeSettings(enabled)
    mgr = FakeManager()
    pics = Recorder(result=_pics() if pics_result is None else pics_result, exc=pics_exc)
    gen = Recorder(result=gen_result)
    resolve_calls = []

    def fake_resolve(*args, **kwargs):
        resolve_calls.append((args, kwargs))
        if resolve_exc is not None:
            raise resolve_exc
        return resolve_result if resolve_result is not None else (PROXY_URL, mgr)

    signals = {name: [] for name in
               ("progress", "finished", "needs_keys", "provider_error", "pics_error", "error")}
    task = SmartUpdateTask("42", "Game", branch="public", require_proxy=ctor_require)
    for sig_name, sink in signals.items():
        getattr(task, sig_name).connect(sink.append)
    if saved_ids is not None:
        task._read_saved_depot_ids = lambda: set(saved_ids)

    # Unique nonexistent bundle path per case: a previous case's saved zip
    # would otherwise satisfy the Tier-0 cache check and skip generation.
    zip_path = Path(tempfile.mkdtemp(dir=_TMP_HOME)) / "bundle.zip"
    with ExitStack() as stack:
        stack.enter_context(patch.object(smart_mod, "DepotKeyManager", FakeDKM))
        stack.enter_context(patch.object(smart_mod, "get_settings", lambda: settings))
        stack.enter_context(patch.object(smart_mod, "get_depot_info_from_api", pics))
        stack.enter_context(patch.object(
            smart_mod.morrenus_api, "generate_single_manifest", gen))
        stack.enter_context(patch.object(
            smart_mod.morrenus_api, "get_manifest_zip_path", lambda *a, **kw: zip_path))
        stack.enter_context(patch("utils.kuroko.resolve_stealth_proxy_url", fake_resolve))
        stack.enter_context(patch("utils.kuroko.ensure_stealth_started", lambda **kw: None))
        if check_result is not None:
            stack.enter_context(patch(
                "utils.depot_utils.check_hubcap_vs_steam_depots",
                lambda *a, **kw: check_result,
            ))
        if socks_missing is not None:
            import importlib.util as _importlib_util

            _real_find_spec = _importlib_util.find_spec

            def _fake_find_spec(name, *args, **kwargs):
                if name == "socks":
                    return None if socks_missing else object()
                return _real_find_spec(name, *args, **kwargs)

            stack.enter_context(patch.object(
                _importlib_util, "find_spec", _fake_find_spec))
        task.run()
    return {"signals": signals, "pics": pics, "gen": gen, "mgr": mgr,
            "resolve_calls": resolve_calls, "settings": settings}


def _terminal_count(signals):
    return sum(len(signals[k]) for k in
               ("finished", "needs_keys", "provider_error", "pics_error", "error"))


def main() -> int:
    from PyQt6.QtWidgets import QApplication
    from core.tasks.smart_update_task import SmartUpdateTask
    from ui.dialogs.library.actions import LibraryActionsMixin

    QApplication.instance() or QApplication([])

    source = (SRC_DIR / "ui" / "dialogs" / "library" / "actions.py").read_text()
    update_all_source = (SRC_DIR / "ui" / "main_window_mixins" / "update_all.py").read_text()

    print("=== SmartUpdateTask runs off the GUI thread ===")
    check("self.executor.submit(_run_task)" in source,
          "the task is submitted to the executor")
    check(source.count("task.run()") == 1,
          "the blocking run exists once, inside the submitted worker")
    for signal in ("progress", "finished", "needs_keys", "provider_error", "pics_error", "error"):
        check(f"task.{signal}.connect(_post_{signal})" in source,
              f"{signal} callbacks are forwarded to the GUI thread")
    for callback in ("_on_progress", "_on_finished", "_on_needs_keys",
                     "_on_provider_error", "_on_pics_error", "_on_crash"):
        check(f"post_to_main_thread({callback}" in source,
              f"{callback} is posted through the main-thread bridge")
    check(hasattr(SmartUpdateTask, "error"),
          "SmartUpdateTask declares the error signal it emits")
    check("task.error.connect(on_provider_error)" in update_all_source,
          "Update All wires the error signal to its skip handler")

    print("=== a terminal failure releases the duplicate guard ===")
    owner = object.__new__(LibraryActionsMixin)
    owner._active_fetches = {"123"}

    class _Button:
        def set_loading(self, _loading):
            pass

        def setEnabled(self, _enabled):
            pass

        def setToolTip(self, _text):
            pass

    class _Dialog:
        validate_btn = _Button()

    import ui.dialogs.game_details.info_tab as info_tab
    seen = []
    original = info_tab.update_validate_button

    def _fake_update(dialog):
        seen.append(str(getattr(dialog, "appid", "")))
        check("123" not in owner._active_fetches,
              "the guard is cleared before the label is recomputed")

    info_tab.update_validate_button = _fake_update
    try:
        LibraryActionsMixin._reset_smart_button(owner, _Dialog(), app_id="123")
    finally:
        info_tab.update_validate_button = original

    check("123" not in owner._active_fetches, "the app is no longer marked in flight")
    check(len(seen) == 1, "the button label was recomputed once")
    check("_reset_smart_button(dialog, app_id=app_id)" in source,
          "failure dialogs pass the app id through the reset helper")

    print("=== stealth disabled: legacy route, resolver untouched ===")
    case = _run_case(enabled=False)
    check(case["resolve_calls"] == [], "resolver not called when stealth is disabled")
    check(case["pics"].calls and case["pics"].calls[0][1].get("proxy_url") is None
          and case["pics"].calls[0][1].get("require_proxy") is False,
          "PICS called with the legacy (no-route) kwargs")
    check(case["gen"].calls and case["gen"].calls[0][1].get("require_proxy") is False,
          "generator called with the legacy (no-route) kwargs")
    check(len(case["signals"]["finished"]) == 1 and _terminal_count(case["signals"]) == 1,
          "disabled run finishes exactly once")

    print("=== stealth enabled: required route on PICS + generator, released once ===")
    case = _run_case(enabled=True)
    check(case["pics"].calls[0][1].get("proxy_url") == PROXY_URL
          and case["pics"].calls[0][1].get("require_proxy") is True
          and case["pics"].calls[0][1].get("force_refresh") is True,
          "PICS receives the explicit required route")
    check(bool(case["gen"].calls) and case["gen"].calls[0][1].get("proxy_url") == PROXY_URL
          and case["gen"].calls[0][1].get("require_proxy") is True,
          "generator receives the same required route snapshot")
    check(case["mgr"].stop_calls == 1, "owned proxy manager stopped exactly once (success)")
    check(len(case["signals"]["finished"]) == 1 and _terminal_count(case["signals"]) == 1,
          "enabled run finishes exactly once")
    check(all(SECRET not in str(m) for m in case["signals"]["progress"]),
          "no proxy secret in progress messages")

    print("=== acquire failure: fail closed, zero network calls, redacted ===")
    case = _run_case(enabled=True, resolve_exc=RuntimeError(f"WARP failed via {SECRET_URL}"))
    check(case["pics"].calls == [] and case["gen"].calls == [],
          "no PICS/generator call when the route cannot be acquired")
    check(len(case["signals"]["error"]) == 1 and _terminal_count(case["signals"]) == 1,
          "acquire failure ends in exactly one error signal")
    check(SECRET not in str(case["signals"]["error"]),
          "acquire failure message carries no proxy secret")
    check(case["mgr"].stop_calls == 0, "no manager to release when resolve itself raised")

    print("=== enabled snapshot + empty resolve: fail closed, manager released ===")
    blank_mgr = FakeManager()
    case = _run_case(enabled=True, resolve_result=("", blank_mgr))
    check(case["pics"].calls == [] and case["gen"].calls == [],
          "empty route under an enabled snapshot makes zero network calls")
    check(len(case["signals"]["error"]) == 1 and _terminal_count(case["signals"]) == 1,
          "empty route ends in exactly one error signal")
    check(blank_mgr.stop_calls == 1, "manager from the empty resolve is still released once")

    print("=== PICS failure: pics_error once, redacted, released ===")
    case = _run_case(enabled=True, pics_exc=RuntimeError(f"PICS boom via {SECRET_URL}"))
    check(len(case["signals"]["pics_error"]) == 1 and _terminal_count(case["signals"]) == 1,
          "PICS exception ends in exactly one pics_error")
    check(SECRET not in str(case["signals"]["pics_error"]),
          "PICS error message redacts the proxy secret")
    check(case["mgr"].stop_calls == 1, "owned proxy manager stopped exactly once (PICS failure)")

    print("=== empty PICS + SOCKS route + missing PySocks: actionable pics_error ===")
    secret_mgr = FakeManager()
    case = _run_case(enabled=True, pics_result={}, socks_missing=True,
                     resolve_result=(SECRET_URL, secret_mgr))
    check(len(case["signals"]["pics_error"]) == 1 and _terminal_count(case["signals"]) == 1,
          "missing PySocks ends in exactly one pics_error")
    _msg = case["signals"]["pics_error"][0] if case["signals"]["pics_error"] else ""
    check("PySocks" in _msg and "ASSella's Python environment" in _msg
          and "restart" in _msg.lower(),
          "missing-PySocks message names PySocks, ASSella's environment, and restart")
    check("Steam PICS returned no data" not in _msg,
          "missing-PySocks message replaces the generic no-data diagnostic")
    check(SECRET not in _msg and "proxyuser" not in _msg and "127.0.0.1" not in _msg,
          "missing-PySocks message carries no credential or proxy info")
    check(case["gen"].calls == [], "no generation attempted on empty PICS (missing PySocks)")
    check(secret_mgr.stop_calls == 1, "owned proxy manager stopped exactly once (missing PySocks)")

    print("=== empty PICS + SOCKS route + PySocks present: generic diagnostic preserved ===")
    case = _run_case(enabled=True, pics_result={}, socks_missing=False)
    check(case["signals"]["pics_error"] == ["Steam PICS returned no data for AppID 42"]
          and _terminal_count(case["signals"]) == 1,
          "PySocks present keeps the generic no-data pics_error")
    check(case["mgr"].stop_calls == 1, "owned proxy manager stopped exactly once (PySocks present)")

    print("=== empty PICS + direct + missing PySocks: generic diagnostic preserved ===")
    case = _run_case(enabled=False, pics_result={}, socks_missing=True)
    check(case["signals"]["pics_error"] == ["Steam PICS returned no data for AppID 42"]
          and _terminal_count(case["signals"]) == 1,
          "direct route keeps the generic no-data pics_error")
    check(case["pics"].calls and case["pics"].calls[0][1].get("proxy_url") is None,
          "direct case really ran with no proxy URL")

    print("=== provider failure: provider_error once, redacted, released ===")
    case = _run_case(enabled=True, gen_result=(None, f"CDN dead via {SECRET_URL}"))
    check(len(case["signals"]["provider_error"]) == 1 and _terminal_count(case["signals"]) == 1,
          "generator failure ends in exactly one provider_error")
    check(SECRET not in str(case["signals"]["provider_error"]),
          "provider error message redacts the proxy secret")
    check(case["mgr"].stop_calls == 1, "owned proxy manager stopped exactly once (provider failure)")

    print("=== a discovered DLC is a choice, not a mandatory update target ===")
    for keyed in (False, True):
        keys = {"10": "ab" * 32}
        if keyed:
            keys["11"] = "bc" * 32
        case = _run_case(
            saved_ids={"10"}, depot_keys=keys,
            pics_result=_pics({"11": {"dlcappid": "11", "manifests": {"public": {"gid": "555"}}}}),
            check_result={"missing_for_fetch": [("11", "555", "New DLC")]},
            gen_result=(_make_manifest_bytes(10, 999), None),
        )
        result = case["signals"]["finished"][0]
        check(result["manifests"] == {"10": "999"} and result["_smart_discovered"] == ["11"]
              and result["_smart_saved_depots"] == ["10"] and not case["signals"]["needs_keys"],
              "DLC discovery never expands or blocks the installed selection")
        check(("11" in result["depots"]) == keyed and ("11" in result["missing_depots_info"]) != keyed,
              "new DLC appears in the correct selector tier")

    print("=== needs_keys after PICS: terminal once, released, no generation ===")
    case = _run_case(
        enabled=True,
        pics_result=_pics({"11": {"manifests": {"public": {"gid": "555"}}}}),
        saved_ids={"10", "11"},
        check_result={"missing_for_fetch": [("11", "555", "New Depot")]},
    )
    check(case["signals"]["needs_keys"] == [["11"]] and _terminal_count(case["signals"]) == 1,
          "new-depot detection ends in exactly one needs_keys")
    check(case["gen"].calls == [], "no generation attempted when keys are needed")
    check(case["mgr"].stop_calls == 1, "owned proxy manager stopped exactly once (needs_keys)")

    print("=== unexpected exception: error signal once, redacted, released ===")
    # Saved-depot reader explodes mid-preparation (after PICS, before generation).
    import core.tasks.smart_update_task as smart_mod
    from unittest.mock import patch as _patch

    signals = {name: [] for name in
               ("finished", "needs_keys", "provider_error", "pics_error", "error")}
    task = SmartUpdateTask("42", "Game", branch="public")
    for sig_name, sink in signals.items():
        getattr(task, sig_name).connect(sink.append)

    def _explode():
        raise RuntimeError(f"mid-prep boom via {SECRET_URL}")

    task._read_saved_depot_ids = _explode
    mgr2 = FakeManager()
    with ExitStack() as stack:
        stack.enter_context(_patch.object(smart_mod, "DepotKeyManager", type("D", (), {
            "get_depot_keys": lambda self, a: {"10": "ab" * 32},
            "get_app_token": lambda self, a: "t"})))
        stack.enter_context(_patch.object(smart_mod, "get_settings", lambda: FakeSettings(True)))
        stack.enter_context(_patch.object(
            smart_mod, "get_depot_info_from_api", lambda *a, **kw: _pics()))
        stack.enter_context(_patch("utils.kuroko.resolve_stealth_proxy_url",
                                   lambda *a, **kw: (PROXY_URL, mgr2)))
        stack.enter_context(_patch("utils.kuroko.ensure_stealth_started", lambda **kw: None))
        task.run()
    check(len(signals["error"]) == 1 and _terminal_count(signals) == 1,
          "unexpected mid-prep exception ends in exactly one error signal")
    check(SECRET not in str(signals["error"]), "unexpected-error message redacts the secret")
    check(mgr2.stop_calls == 1, "owned proxy manager stopped exactly once (unexpected exception)")

    print("=== no cached keys: needs_keys before any acquire (no tunnel build) ===")
    case = _run_case(enabled=True, depot_keys={})
    check(case["resolve_calls"] == [], "resolver not called when the run ends locally")
    check(case["signals"]["needs_keys"] == [[]] and _terminal_count(case["signals"]) == 1,
          "empty key cache ends in needs_keys([])")

    print("=== job policy: explicit ctor flag is immutable, helper contract ===")
    import core.tasks.smart_update_task as smart_mod2
    from core.tasks.smart_update_task import acquire_preparation_proxy

    def _exploding_settings():
        raise AssertionError("settings must not be read for required=False")

    with patch.object(smart_mod2, "get_settings", _exploding_settings):
        got = acquire_preparation_proxy(False)
    check(got == (None, None, False),
          "required=False returns the legacy tuple without reading settings")

    with patch.object(smart_mod2, "get_settings", lambda: FakeSettings(False)), \
         patch("utils.kuroko.resolve_stealth_proxy_url", return_value=(None, None)), \
         patch("utils.kuroko.ensure_stealth_started", lambda **kw: None):
        try:
            acquire_preparation_proxy(True)
            raised = False
        except RuntimeError as e:
            raised = SECRET not in str(e)
    check(raised, "required=True with Stealth now disabled fails closed, redacted")

    case = _run_case(enabled=False, ctor_require=True, resolve_result=(None, None))
    check(case["pics"].calls == [] and case["gen"].calls == []
          and len(case["signals"]["error"]) == 1,
          "ctor required=True + current settings off: error, zero remote calls")

    case = _run_case(enabled=True, ctor_require=False)
    check(case["resolve_calls"] == []
          and case["pics"].calls[0][1].get("require_proxy") is False
          and len(case["signals"]["finished"]) == 1
          and case["mgr"].stop_calls == 0,
          "ctor required=False + current settings on: direct legacy run, resolver untouched")

    print("=== entrypoint continuations carry the dispatch snapshot (real _handle_smart_update) ===")

    def _entry_case(*, dkm_flip, flip_on_download):
        import core.morrenus_api as morrenus_api
        from core.tasks.smart_update_task import SmartUpdateTask as _RealTask
        from ui.dialogs.library.actions import LibraryActionsMixin as _Actions

        settings = FakeSettings(True)  # enabled at dispatch
        state = {"keys_ready": False}

        class FakeDKM:
            def get_depot_keys(self, appid):
                if state["keys_ready"]:
                    return {"10": "ab" * 32}
                if dkm_flip:
                    settings._values["enable_stealth_proxy"] = False
                return {}

            def get_app_token(self, appid):
                return "tok"

        ctor_flags = []

        class RecordingTask(_RealTask):
            def __init__(self, *a, **kw):
                ctor_flags.append(kw.get("require_proxy"))
                super().__init__(*a, **kw)

        created_mgrs = []
        resolve_seen = []

        def fake_resolve(*a, **kw):
            enabled_now = settings._values["enable_stealth_proxy"]
            resolve_seen.append(enabled_now)
            if not enabled_now:
                return None, None
            mgr = FakeManager()
            created_mgrs.append(mgr)
            return PROXY_URL, mgr

        download_calls = []

        def fake_download(*a, **kw):
            download_calls.append((a, kw))
            state["keys_ready"] = True
            if flip_on_download:
                settings._values["enable_stealth_proxy"] = False
            return "/tmp/bundle.zip", None

        pz_ran = []

        class FakePZ:
            def run(self, path, **kw):
                pz_ran.append((path, kw))

        class SyncExecutor:
            def submit(self, fn, *a, **kw):
                return fn(*a, **kw)

        failures = []
        host = object.__new__(_Actions)
        host.settings = settings
        host.executor = SyncExecutor()
        host._active_fetches = set()
        host._submit_job = lambda *a: None
        host._smart_update_failed = (
            lambda name, dialog, message, app_id="": failures.append(message)
        )
        pics = Recorder(result=_pics())
        gen = Recorder(result=(b"m", None))
        release_calls = []
        zip_path = Path(tempfile.mkdtemp(dir=_TMP_HOME)) / "bundle.zip"

        with ExitStack() as stack:
            stack.enter_context(patch.object(smart_mod2, "SmartUpdateTask", RecordingTask))
            stack.enter_context(patch.object(smart_mod2, "DepotKeyManager", FakeDKM))
            stack.enter_context(patch("managers.depot_key_manager.DepotKeyManager", FakeDKM))
            stack.enter_context(patch.object(smart_mod2, "get_settings", lambda: settings))
            stack.enter_context(patch.object(smart_mod2, "get_depot_info_from_api", pics))
            stack.enter_context(patch.object(
                smart_mod2.morrenus_api, "generate_single_manifest", gen))
            stack.enter_context(patch.object(
                smart_mod2.morrenus_api, "get_manifest_zip_path", lambda *a, **kw: zip_path))
            stack.enter_context(patch.object(
                smart_mod2, "release_preparation_proxy",
                lambda mgr: release_calls.append(mgr)))
            stack.enter_context(patch("utils.kuroko.resolve_stealth_proxy_url", fake_resolve))
            stack.enter_context(patch("utils.kuroko.ensure_stealth_started", lambda **kw: None))
            stack.enter_context(patch(
                "core.manifest_provider.get_active_provider_label", return_value="Hubcap"))
            stack.enter_context(patch.object(morrenus_api, "download_manifest", fake_download))
            stack.enter_context(patch("core.tasks.process_zip_task.ProcessZipTask", FakePZ))
            stack.enter_context(patch(
                "utils.main_thread.post_to_main_thread", side_effect=lambda f, *a: f(*a)))
            _Actions._handle_smart_update(
                host, "42", "Game", {"appid": "42"}, None, branch="public")
        return {"ctor_flags": ctor_flags, "download": download_calls, "pics": pics,
                "gen": gen, "failures": failures, "release_calls": release_calls,
                "created_mgrs": created_mgrs, "pz_ran": pz_ran,
                "resolve_seen": resolve_seen}

    case = _entry_case(dkm_flip=True, flip_on_download=False)
    check(case["ctor_flags"] == [True], "dispatch snapshots required=True into the task ctor")
    check(case["download"] == [] and case["pics"].calls == [],
          "settings OFF before repair: key-repair bundle fetch never attempted")
    check(len(case["failures"]) == 1 and "was not attempted" in case["failures"][0],
          "repair fails closed with the actionable not-attempted error")

    case = _entry_case(dkm_flip=False, flip_on_download=True)
    check(case["ctor_flags"] == [True, True],
          "retry re-dispatch carries the same required=True snapshot")
    check(len(case["download"]) == 1
          and case["download"][0][1].get("require_proxy") is True,
          "repair download ran under the required route before the flip")
    check(case["pics"].calls == [] and case["gen"].calls == [],
          "settings OFF before retry: retry task makes zero remote calls")
    check(len(case["failures"]) == 1 and "preparation failed" in case["failures"][0],
          "retry fails closed at acquire with the preparation error")
    check(case["release_calls"] and case["release_calls"][0] is case["created_mgrs"][0],
          "repair lease released exactly once (first release is its manager)")

    print("=== _fetch_game_manifest entry: snapshot before preflight, carried downstream ===")

    def _fetch_case(*, enabled, flip_in_preflight=False, fresh_zip=False,
                    recovered=False):
        import ui.dialogs.library.actions as actions_mod
        from managers.voices_manager import VoicesManager
        from types import SimpleNamespace

        settings = FakeSettings(enabled)
        tmpdir = Path(tempfile.mkdtemp(dir=_TMP_HOME))
        zip_path = tmpdir / "accela_fetch_42.zip"
        if fresh_zip:
            zip_path.write_bytes(b"PK-fake-bundle")

        keys_calls = []
        contents_calls = []

        def fake_keys(*a, **kw):
            keys_calls.append((a, kw))
            if flip_in_preflight:
                settings._values["enable_stealth_proxy"] = False
            return {"existing_depot_ids": {"11"} if recovered else set()}

        def fake_contents(*a, **kw):
            contents_calls.append((a, kw))
            return {"depot_ids": set()}

        class FakeDB:
            def get_missing_hubcap_depots(self, appid):
                return [{"depot_id": "11"}]

        host = object.__new__(LibraryActionsMixin)
        host.settings = settings
        host._active_fetches = set()
        handle_calls = []
        submit_calls = []
        host._handle_smart_update = lambda *a, **kw: handle_calls.append((a, kw))
        host._submit_job = lambda *a: submit_calls.append(a)
        host._is_manifest_fresh = lambda appid, branch: fresh_zip

        game = {"appid": "42", "game_name": "Game",
                "update_status": "update_available", "buildid": "1"}
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                VoicesManager, "get_instance",
                return_value=SimpleNamespace(get_recommendation=lambda *a: None)))
            stack.enter_context(patch(
                "managers.db_manager.DatabaseManager", lambda: FakeDB()))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_manifest_zip_path",
                lambda *a, **kw: zip_path))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_hubcap_depot_keys", fake_keys))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_manifest_contents", fake_contents))
            LibraryActionsMixin._fetch_game_manifest(
                host, game, dialog=None, branch="public")
        return {"keys_calls": keys_calls, "contents_calls": contents_calls,
                "handle": handle_calls, "submit": submit_calls,
                "settings": settings}

    case = _fetch_case(enabled=True, flip_in_preflight=True)
    check(len(case["keys_calls"]) == 1
          and case["keys_calls"][0][1].get("allow_network") is False,
          "required preflight: key index asked local-only (allow_network=False)")
    check(case["contents_calls"] == [],
          "required preflight: zero remote manifest-contents calls (cold cache)")
    check(len(case["handle"]) == 1
          and case["handle"][0][1].get("require_proxy") is True,
          "settings flipped OFF during preflight: SmartTask still gets require_proxy=True")

    case = _fetch_case(enabled=True, fresh_zip=True)
    check(case["contents_calls"] == [] and case["submit"]
          and case["submit"][0][1].get("_require_proxy") is True,
          "local fresh-ZIP branch queues game_data with _require_proxy=True")

    case = _fetch_case(enabled=False, recovered=True)
    check(case["keys_calls"][0][1].get("allow_network") is True
          and len(case["contents_calls"]) == 1,
          "Stealth off: preflight keeps legacy remote index+contents calls")
    check(len(case["handle"]) == 1
          and case["handle"][0][1].get("require_proxy") is False,
          "Stealth off: SmartTask gets require_proxy=False (legacy)")

    print("=== real chain: _fetch_game_manifest -> real _submit_job -> real ProcessZipTask ===")

    def _real_chain_case(*, appid, flip_in_preflight):
        import zipfile as _zipfile
        from types import SimpleNamespace

        import core.morrenus_api as morrenus_api_mod
        import ui.dialogs.library.actions as actions_mod
        from managers.depot_key_manager import DepotKeyManager as _DKM
        from managers.voices_manager import VoicesManager

        settings = FakeSettings(True)
        tmpdir = Path(tempfile.mkdtemp(dir=_TMP_HOME))
        zip_path = tmpdir / f"accela_fetch_{appid}.zip"
        key = "a1b2c3d4e5f6a7b8" * 4
        lua = (f'addappid({appid}, 1, "{key}") -- Test Game\n'
               f'addappid(10, 1, "{key}")\n')
        with _zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(f"{appid}.lua", lua)
            zf.writestr("10_999.manifest", _make_manifest_bytes(10, 999))

        mgr = FakeManager()
        contents_calls = []

        def fake_keys(*a, **kw):
            if flip_in_preflight:
                settings._values["enable_stealth_proxy"] = False
            return {"existing_depot_ids": set()}

        def fake_resolve(*a, **kw):
            if not settings._values["enable_stealth_proxy"]:
                return None, None
            return PROXY_URL, mgr

        class FakeDB:
            def get_missing_hubcap_depots(self, appid_):
                return [{"depot_id": "11"}]

        pics = Recorder(result={
            "name": "Test Game", "installdir": "Game", "buildid": "777",
            "depots": {
                "10": {"name": "Main Depot",
                       "manifests": {"public": {"gid": "999", "size": "10"}}},
                "11": {"name": "Extra Depot",
                       "manifests": {"public": {"gid": "555", "size": "10"}}},
            }})
        gen = Recorder(result=(_make_manifest_bytes(11, 555), None))
        emitted = []

        class _Sig:
            def emit(self, *a):
                emitted.append(a)

        class SyncExecutor:
            def submit(self, fn, *a, **kw):
                return fn(*a, **kw)

        host = object.__new__(LibraryActionsMixin)
        host.settings = settings
        host.executor = SyncExecutor()
        host._active_fetches = set()
        host._is_manifest_fresh = lambda appid_, branch: True
        host.zip_parse_complete = _Sig()

        game = {"appid": str(appid), "game_name": "Game",
                "update_status": "update_available", "buildid": "1"}
        fake_dialog = SimpleNamespace(validate_btn=object())
        with ExitStack() as stack:
            stack.enter_context(patch.object(
                VoicesManager, "get_instance",
                return_value=SimpleNamespace(get_recommendation=lambda *a: None)))
            stack.enter_context(patch(
                "managers.db_manager.DatabaseManager", lambda: FakeDB()))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_manifest_zip_path",
                lambda *a, **kw: zip_path))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_hubcap_depot_keys", fake_keys))
            stack.enter_context(patch.object(
                actions_mod.morrenus_api, "get_manifest_contents",
                lambda *a, **kw: contents_calls.append((a, kw)) or {"depot_ids": set()}))
            stack.enter_context(patch("core.steam_api.get_depot_info_from_api", pics))
            stack.enter_context(patch.object(
                morrenus_api_mod, "generate_single_manifest", gen))
            stack.enter_context(patch(
                "utils.kuroko.resolve_stealth_proxy_url", fake_resolve))
            stack.enter_context(patch(
                "utils.kuroko.ensure_stealth_started", lambda **kw: None))
            stack.enter_context(patch.object(tempfile, "gettempdir", lambda: str(tmpdir)))
            stack.enter_context(patch(
                "core.tasks.process_zip_task.get_base_path", lambda: tmpdir))
            LibraryActionsMixin._fetch_game_manifest(
                host, game, dialog=fake_dialog, branch="public")
        dkm_keys = _DKM().get_depot_keys(str(appid)) or {}
        return {"emitted": emitted, "pics": pics, "gen": gen, "mgr": mgr,
                "contents": contents_calls, "dkm_keys": dkm_keys}

    case = _real_chain_case(appid=42, flip_in_preflight=False)
    check(case["contents"] == [], "real chain: required preflight made no contents call")
    check(len(case["emitted"]) == 1 and case["emitted"][0][0] is not None,
          "real chain: first parse completed via zip_parse_complete")
    if case["emitted"]:
        parsed0, _fp, queued_game_data = case["emitted"][0][:3]
        check(parsed0.get("_require_proxy") is True,
              "real chain: first parse result stamped _require_proxy=True for queued reparse")
        check(queued_game_data.get("_require_proxy") is True,
              "real chain: submitted game_data carries the bool flag (no URL)")
    check(bool(case["pics"].calls)
          and all(kw.get("proxy_url") == PROXY_URL and kw.get("require_proxy") is True
                  for _a, kw in case["pics"].calls),
          "real chain: FIRST parse PICS legs ran under the required route")
    check(bool(case["gen"].calls)
          and all(kw.get("require_proxy") is True for _a, kw in case["gen"].calls),
          "real chain: FIRST parse generator leg ran under the required route")
    check(case["mgr"].stop_calls == 1, "real chain: parser lease released exactly once")

    case = _real_chain_case(appid=424242, flip_in_preflight=True)
    check(case["pics"].calls == [] and case["gen"].calls == [],
          "settings OFF before first parse: zero remote calls (fail closed at reacquire)")
    check(len(case["emitted"]) == 1 and case["emitted"][0][0] is None,
          "settings OFF before first parse: parse aborted, emitted None")
    check(case["dkm_keys"] == {},
          "settings OFF before first parse: no keys persisted (aborted before parse)")

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for failure in _failures:
            print(f"  - {failure}")
        return 1
    print(f"ALL SMART UPDATE THREADING TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
