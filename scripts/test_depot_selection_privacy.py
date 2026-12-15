#!/usr/bin/env python3
"""Required-Stealth privacy gates for DepotSelectionDialog (real constructors).

A flagged (require_proxy=True) dialog must never start unrouted online work:
artwork, edition prefetch, network enrichment, missing-depot contents
recovery, branch PICS lookups, on-demand manifest generation, and Browse
Files listing all stay local/skipped or refuse actionably — while the
unflagged default keeps every legacy worker start.

Real DepotSelectionDialog / SingleDepotSelectionDialog constructors run
offscreen (following test_depot_dialog_build's hermetic pattern); only
transports, thread starters, and the DB layer are stubbed. No network.

    QT_QPA_PLATFORM=offscreen python3 scripts/test_depot_selection_privacy.py
"""
import atexit
import os
import sys
import tempfile
import types
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

# TemporaryDirectory-owned test root with immediate atexit cleanup (no
# bare mkdtemp leak); postprocess checks root absence externally.
_TMPDIR_OBJ = tempfile.TemporaryDirectory(prefix="assella-privacytest-")
_TMP = _TMPDIR_OBJ.name
atexit.register(_TMPDIR_OBJ.cleanup)
os.environ["HOME"] = _TMP
os.environ["XDG_CONFIG_HOME"] = _TMP
os.environ["XDG_DATA_HOME"] = _TMP
os.environ["XDG_CACHE_HOME"] = _TMP
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", _TMP)

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

_failures = []
PASSED = 0


def check(cond, label):
    global PASSED
    if cond:
        PASSED += 1
    print(f"  [{'ok' if cond else 'FAIL'}] {label}")
    if not cond:
        _failures.append(label)
    return bool(cond)


def _apply_mask_keys(master=None, cdn=None, live=None, third=None):
    """Set/clear stealth masking keys on the hermetic real settings."""
    from utils.settings import get_settings

    _s = get_settings()
    for _k, _v in (
        ("enable_stealth_proxy", master),
        ("stealth_mask_cdn", cdn),
        ("stealth_mask_live_api", live),
        ("stealth_mask_third_party", third),
    ):
        if _v is None:
            try:
                _s.remove(_k)
            except Exception:
                _s.setValue(_k, False)
        else:
            _s.setValue(_k, _v)
    _s.sync()


def _stub_db_manager():
    if "managers.db_manager" in sys.modules:
        return

    class _FakeDatabaseManager:
        def __init__(self, *a, **kw):
            pass

        def get_depot_enrichments(self, app_id):
            return {}

        def get_app_info(self, app_id):
            return None

        def get_header_url(self, app_id):
            return ""

        def save_depot_enrichments(self, *a, **kw):
            pass

        def upsert_app_info(self, *a, **kw):
            pass

        def clear_missing_hubcap_depot(self, *a, **kw):
            pass

        def get_missing_hubcap_depots(self, app_id):
            return []

        def get_at0m_update_status(self, app_id):
            return None

    mod = types.ModuleType("managers.db_manager")
    mod.DatabaseManager = _FakeDatabaseManager
    sys.modules["managers.db_manager"] = mod


def _generic_depots(n):
    return {
        str(1000 + i): {"desc": f"Depot {1000 + i}", "manifest_id": "111"}
        for i in range(n)
    }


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


class _Recorder:
    def __init__(self, result=None, fn=None):
        self.result = result
        self.fn = fn
        self.calls = []

    def __call__(self, *a, **kw):
        self.calls.append((a, kw))
        if self.fn is not None:
            return self.fn(*a, **kw)
        return self.result


class _FakeSig:
    def connect(self, *a, **kw):
        pass


def main() -> int:
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    _stub_db_manager()

    import threading as _threading_mod

    from core.steamdb_scraper import SteamDBScraper
    from ui.dialogs.depot_selection.dialog import DepotSelectionDialog
    from ui.dialogs.single_depot_dialog import SingleDepotSelectionDialog
    from utils.image_fetcher import ImageFetcher

    transports = {
        "pics": _Recorder(result={}),
        "steamcmd": _Recorder(result={}),
        "resolve_names": _Recorder(result={}),
        "contents": _Recorder(result={}),
        "hubcap_keys": _Recorder(result={}),
        "scraper_depots": _Recorder(result={}),
        "scraper_store": _Recorder(result={}),
        "generate": _Recorder(result=(b"x", None)),
        "release_states": _Recorder(result={}),
    }
    artwork_starts = []
    edition_threads = []
    py_threads = []

    class FakeEditionThread:
        def __init__(self, app_id, depots, language="english"):
            edition_threads.append(self)
            self.resolved = _FakeSig()
            self.finished = _FakeSig()
            self.started = False

        def start(self):
            self.started = True

    class FakePyThread:
        def __init__(self, target=None, daemon=None, **kw):
            py_threads.append(self)
            self._target = target
            self.started = False

        def start(self):
            self.started = True

    def reset():
        for rec in transports.values():
            rec.calls.clear()
        artwork_starts.clear()
        edition_threads.clear()
        py_threads.clear()

    warnings = []

    class FakeTMB:
        class StandardButton:
            Yes = 1
            No = 2

        @staticmethod
        def warning(parent, title, text, *a, **kw):
            warnings.append((title, text))

        @staticmethod
        def question(parent, title, text, *a, **kw):
            warnings.append((title, text))
            return FakeTMB.StandardButton.No

        @staticmethod
        def critical(parent, title, text, *a, **kw):
            warnings.append((title, text))

        @staticmethod
        def information(parent, title, text, *a, **kw):
            warnings.append((title, text))

    import ui.dialogs.depot_selection._mixins.branch_build as branch_mod
    import ui.dialogs.depot_selection._mixins.files as files_mod
    import ui.dialogs.depot_selection._mixins.selection as selection_mod
    import ui.dialogs.single_depot_dialog as single_mod

    dump_runner_calls = []

    class FakeDumpRunner:
        def __init__(self, *a, **kw):
            dump_runner_calls.append((a, kw))

        def start(self):
            pass

    build_dlg_constructions = []

    class FakeBuildSelectionDialog:
        def __init__(self, *a, **kw):
            build_dlg_constructions.append((a, kw))

        def exec(self):
            return 0

    # ExitStack (not one giant multi-item `with`, which desugars into
    # nested blocks and trips CPython's static nesting limit once inner
    # patch blocks are added below).
    with ExitStack() as _stack:
        _stack.enter_context(patch.object(
            ImageFetcher, "start", lambda self: artwork_starts.append(1)))
        _stack.enter_context(patch.object(
            selection_mod, "_EditionResolveThread", FakeEditionThread))
        _stack.enter_context(patch.object(_threading_mod, "Thread", FakePyThread))
        _stack.enter_context(patch(
            "core.steam_api.get_depot_info_from_api", transports["pics"]))
        _stack.enter_context(patch(
            "core.steam_api.fetch_steamcmd_info", transports["steamcmd"]))
        _stack.enter_context(patch(
            "core.steam_api.resolve_unresolved_depot_names", transports["resolve_names"]))
        _stack.enter_context(patch(
            "core.manifest_provider.get_manifest_contents", transports["contents"]))
        _stack.enter_context(patch(
            "core.manifest_provider.get_hubcap_depot_keys", transports["hubcap_keys"]))
        _stack.enter_context(patch(
            "core.steam_api.resolve_dlc_release_states", transports["release_states"]))
        _stack.enter_context(patch.object(
            SteamDBScraper, "get_app_depots", transports["scraper_depots"]))
        _stack.enter_context(patch.object(
            SteamDBScraper, "_fetch_depots_fallback_steam_store", transports["scraper_store"]))
        _stack.enter_context(patch(
            "core.morrenus_api.generate_single_manifest", transports["generate"]))
        _stack.enter_context(patch.object(branch_mod, "ThemedMessageBox", FakeTMB))
        _stack.enter_context(patch.object(files_mod, "ThemedMessageBox", FakeTMB))
        _stack.enter_context(patch.object(files_mod, "ManifestDumpRunner", FakeDumpRunner))
        _stack.enter_context(patch.object(single_mod, "ThemedMessageBox", FakeTMB))
        _stack.enter_context(patch(
            "ui.dialogs.build_selection_dialog.BuildSelectionDialog",
            FakeBuildSelectionDialog))
        _stack.enter_context(patch.object(single_mod, "ManifestDumpRunner", FakeDumpRunner))

        print("=== flagged multi-depot dialog: no automatic online work starts ===")
        _apply_mask_keys(True, True, True, True)
        reset()
        dlg = DepotSelectionDialog(
            "2185060", "Flagged Game", _generic_depots(3),
            header_url="", show_storage=False, is_single_depot=False,
            missing_hubcap_depots={"1004": "no key"},
            missing_depots_info={"1004": {"name": "Missing DLC"}},
            branch="public", branches={"public": {"buildid": "777"}, "public_beta": {}},
            current_build_id="777", require_proxy=True,
        )
        check(getattr(dlg, "_require_proxy", None) is True, "flag stored from ctor")
        check(not artwork_starts, "artwork fetcher never started")
        check(not edition_threads, "edition prefetch thread never started")
        check(not py_threads, "no enrichment/contents worker threads started")
        check(all(not r.calls for r in transports.values()),
              "zero transport calls on open (PICS/SteamCMD/contents/scraper/generate)")
        check(dlg._is_checking_missing_contents is False
              and not dlg._spinner_timer.isActive(),
              "missing-contents spinner settled (not forever loading)")

        print("=== flagged branch change without local manifests refuses untouched ===")
        warnings.clear()
        dlg._on_branch_changed("public_beta")
        check(transports["pics"].calls == [], "branch refusal: zero PICS calls")
        check(dlg.branch == "public" and dlg.current_build_id == "777"
              and dlg._is_build_pinned is False and dlg._manifest_overrides == {},
              "branch refusal: branch/build/pin/overrides retained")
        combo = getattr(dlg, "branch_combo", None)
        check(combo is not None and combo.currentText() == "public",
              "branch refusal: combo visible selection restored")
        check(any("Branch Change Unavailable" in t for t, _ in warnings),
              "branch refusal is actionable (warning shown)")

        print("=== flagged Builds button refuses before launching build browser ===")
        _state_before = (dlg.branch, dlg.current_build_id, dlg._selected_build_id,
                         dlg._is_build_pinned, dict(dlg._manifest_overrides),
                         dlg.get_selected_depots())
        warnings.clear()
        build_dlg_constructions.clear()
        dlg._on_builds_clicked()
        check(not build_dlg_constructions,
              "builds refusal: BuildSelectionDialog never constructed")
        check(any("Browse Builds Unavailable" in t for t, _ in warnings),
              "builds refusal is actionable (manual click is not proxy consent)")
        _state_after = (dlg.branch, dlg.current_build_id, dlg._selected_build_id,
                        dlg._is_build_pinned, dict(dlg._manifest_overrides),
                        dlg.get_selected_depots())
        check(_state_before == _state_after,
              "builds refusal: branch/build/pin/overrides/selection unchanged")

        print("=== flagged Browse Files and accept-generation refuse with zero network ===")
        warnings.clear()
        dump_runner_calls.clear()
        dlg._on_select_files_clicked()
        check(not dump_runner_calls, "Browse Files refused before dump runner creation")
        check(any("Browse Files Unavailable" in t for t, _ in warnings),
              "Browse Files refusal is actionable")

        # Select depot 1000 (first row) and mark it recovered-but-not-on-disk.
        dlg._recovered_depots_map = {"1000": "999"}
        for row in range(dlg.table_widget.rowCount()):
            item = dlg.table_widget.item(row, 0)
            if item is not None and str(item.data(0x100)) == "1000":
                from PyQt6.QtCore import Qt as _Qt
                item.setCheckState(_Qt.CheckState.Checked)
                break
        warnings.clear()
        transports["generate"].calls.clear()
        # The accept-time refusal helper lives in the metadata mixin.
        import ui.dialogs.depot_selection._mixins.metadata as metadata_mod
        with patch.object(metadata_mod, "ThemedMessageBox", FakeTMB):
            dlg.accept()
        check(transports["generate"].calls == [],
              "accept refusal: zero manifest generations attempted")
        check(any("Manifest Generation Unavailable" in t for t, _ in warnings),
              "accept refusal is actionable")
        check("1000" in dlg.get_selected_depots(),
              "accept refusal: selection intact (no silent depot drop)")
        check(dlg.result() == 0, "accept refusal: dialog did not accept")

        print("=== flagged Move-to-AT0-M refuses before any migration/config call ===")
        _mig_calls = {"can_use": 0, "plan": 0, "migrate": 0}

        def _can_use(*a, **kw):
            _mig_calls["can_use"] += 1
            return True, ""

        def _plan(*a, **kw):
            _mig_calls["plan"] += 1
            return types.SimpleNamespace(eligible_games=[{}], skipped_games=[])

        def _migrate(*a, **kw):
            _mig_calls["migrate"] += 1
            return {"success": True}

        warnings.clear()
        with patch("utils.plugin_games.can_use_atom_mode", _can_use), \
             patch("utils.atom_migration_plan.build_migration_plan", _plan), \
             patch("utils.plugin_games.migrate_game_to_atom", _migrate), \
             patch("ui.dialogs.themed_message_box.ThemedMessageBox", FakeTMB):
            dlg._handle_move_to_atom_clicked()
        check(_mig_calls == {"can_use": 0, "plan": 0, "migrate": 0},
              "migration refusal: zero plan/migration calls (no key refetch, no config)")
        check(any("AT0-M Migration Unavailable" in t for t, _ in warnings),
              "migration refusal is actionable")
        dlg.close()

        print("=== flagged single-depot factory route ===")
        reset()
        warnings.clear()
        dlg2 = DepotSelectionDialog(
            "730", "Single Game", _generic_depots(1),
            show_storage=False, is_single_depot=True,
            branch="public", branches={"public": {}, "beta": {}},
            current_build_id="5", require_proxy=True,
        )
        check(isinstance(dlg2, SingleDepotSelectionDialog),
              "single-depot factory route still applies")
        check(getattr(dlg2, "_require_proxy", None) is True, "single: flag stored")
        check(not artwork_starts, "single: artwork fetcher never started")
        check(all(not r.calls for r in transports.values()),
              "single: zero transport calls on open")
        dlg2._on_branch_changed("beta")
        check(transports["pcs"].calls == [] if "pcs" in transports else transports["pics"].calls == [],
              "single: branch refusal made zero PICS calls")
        check(dlg2.branch == "public", "single: branch retained on refusal")
        warnings.clear()
        build_dlg_constructions.clear()
        _single_state = (dlg2.branch, dlg2.current_build_id, dlg2._is_build_pinned,
                         dict(dlg2._manifest_overrides))
        dlg2._on_builds_clicked()
        check(not build_dlg_constructions
              and any("Browse Builds Unavailable" in t for t, _ in warnings),
              "single: Builds button refuses before launching build browser")
        check(_single_state == (dlg2.branch, dlg2.current_build_id,
                                dlg2._is_build_pinned, dict(dlg2._manifest_overrides)),
              "single: builds refusal leaves branch/build/pin/overrides unchanged")
        dump_runner_calls.clear()
        dlg2._on_select_files_clicked()
        check(not dump_runner_calls, "single: Browse Files refused before dump runner")
        dlg2.close()
        _apply_mask_keys()

        print("=== flagged AT0-M DLC branch opens panel in require_proxy mode ===")
        import ui.dialogs.library.actions as actions_mod
        from types import SimpleNamespace as _NS
        from ui.dialogs.library.actions import LibraryActionsMixin

        atom_host = object.__new__(LibraryActionsMixin)
        atom_host._active_fetches = {"42"}
        atom_host.accept = lambda: None
        _dismissed = []
        _resets = []
        atom_host._dismiss_steam_loading_overlay = lambda: _dismissed.append(1)
        atom_host._reset_smart_button = lambda dialog=None, app_id="": _resets.append(app_id)
        atom_host._resolve_depot_selection = lambda **kw: _NS(
            selected_depots=["10"], cached_selected=[], should_prompt=True, auto_skip=False)
        atom_constructions = []

        class _FakeAtomDlg:
            def __init__(self, *a, **kw):
                atom_constructions.append(kw)

            def exec(self):
                return 1

        _game_atom = {"appid": "42", "game_name": "G", "_is_atom_dlc": True,
                      "_smart_update": True, "branch": "public"}
        _game_atom_before = dict(_game_atom)
        _parsed_atom = {"appid": "42", "game_name": "G",
                        "depots": {"10": {"desc": "x"}},
                        "_smart_update": True, "_require_proxy": True}
        warnings.clear()
        with patch("ui.dialogs.atom_dlc_setup_dialog.AtomDlcSetupDialog", _FakeAtomDlg), \
             patch.object(actions_mod, "ThemedMessageBox", FakeTMB), \
             patch("utils.settings.get_settings",
                   lambda: _NS(value=lambda *a, **kw: None, setValue=lambda *a: None)):
            LibraryActionsMixin._on_zip_parse_complete(
                atom_host, _parsed_atom, "/tmp/x.zip", _game_atom, None)
        check(len(atom_constructions) == 1
              and atom_constructions[0].get("require_proxy") is True,
              "AT0-M flagged: panel constructed with require_proxy=True")
        check(not any("AT0-M DLC Setup Unavailable" in t for t, _ in warnings),
              "AT0-M flagged: no refusal warning issued")
        check(_game_atom == _game_atom_before and _resets == [],
              "AT0-M flagged: game_data unchanged, smart button not reset")

        print("=== real depots panel in dlc_setup+require_proxy starts no threads ===")
        _apply_mask_keys(True, True, True, True)
        reset()
        try:
            from ui.dialogs.game_details.depots_tab import build_depots_panel
            _fake_dialog = _NS(
                appid="1435790",
                game_data={"appid": "1435790", "game_name": "Escape Sim",
                           "depots": {}, "dlcs": {}, "keys": {}},
                accent_color="#4CAF50",
            )
            _panel = build_depots_panel(
                _fake_dialog, mode="dlc_setup", require_proxy=True)
            _ctrl = getattr(_panel, "_depots_controller", None)
            check(_ctrl is not None and getattr(_ctrl, "_require_proxy", None) is True
                  and not py_threads,
                  "real panel dlc_setup+require_proxy: flag stored, no threads started")
            check(_ctrl is not None and hasattr(_ctrl, "refetch_btn")
                  and not _ctrl.refetch_btn.isEnabled()
                  and _ctrl.refetch_btn.toolTip() == "Unavailable while third-party lookups are masked by Stealth",
                  "real panel flagged+cat3-masked: refetch disabled with masked tooltip")
            if _ctrl is not None and hasattr(_ctrl, "container"):
                _ctrl.container.close()
        except Exception as _panel_err:  # fall back to guard unit-style
            print(f"  [note] real panel construction unavailable here: {_panel_err}")
            from ui.dialogs.game_details.depots_tab_mixins.enrichment import (
                DepotsEnrichmentMixin as _EnrichMixin,
            )
            _guard = object.__new__(_EnrichMixin)
            _guard._require_proxy = True
            _guard.appid_str = "1435790"
            _guard.refetch_btn = _NS(
                setEnabled=lambda _v: None, setToolTip=lambda _t: None)
            py_threads.clear()
            _guard._init_quota_checks()
            _guard._schedule_background_tasks()
            check(not py_threads,
                  "enrichment guards: quota thread skipped and schedule returns early")
        _apply_mask_keys()

        print("=== flagged header image uses local cache only ===")
        _apply_mask_keys(True, True, True, True)
        reset()
        from PyQt6.QtCore import QBuffer as _QBuffer, QIODevice as _QIODevice
        from PyQt6.QtGui import QColor as _QColor, QPixmap
        _pm = QPixmap(184, 86)
        _pm.fill(_QColor(20, 30, 40))
        _buf = _QBuffer()
        _buf.open(_QIODevice.OpenModeFlag.WriteOnly)
        _pm.save(_buf, "PNG")
        _png = bytes(_buf.data())
        _buf.close()
        ImageFetcher.put_to_session_cache("999888", _png)
        _hdr_dlg = DepotSelectionDialog(
            "999888", "Cached Header", _generic_depots(2),
            header_url="", show_storage=False, is_single_depot=False,
            branch="public", branches={"public": {}},
            current_build_id="1", require_proxy=True,
        )
        _hdr_pm = _hdr_dlg.header_label.pixmap()
        check(_hdr_pm is not None and not _hdr_pm.isNull()
              and _hdr_dlg.header_label.text() == "",
              "flagged header: cached pixmap shown (not 'No Image' text)")
        check(not artwork_starts and not py_threads and not edition_threads,
              "flagged header: no fetcher/thread/network started")
        _hdr_dlg.close()
        reset()
        _hdr_miss = DepotSelectionDialog(
            "999889", "Missing Header", _generic_depots(2),
            header_url="", show_storage=False, is_single_depot=False,
            branch="public", branches={"public": {}},
            current_build_id="1", require_proxy=True,
        )
        _miss_pm = _hdr_miss.header_label.pixmap()
        check(_miss_pm is None or _miss_pm.isNull(),
              "flagged header cache miss: no pixmap shown (network stays blocked)")
        check(not artwork_starts,
              "flagged header cache miss: no network fetch started")
        _hdr_miss.close()
        _apply_mask_keys()

        print("=== unflagged constructor keeps legacy worker starts (fakes) ===")
        reset()
        dlg3 = DepotSelectionDialog(
            "2185060", "Legacy Game", _generic_depots(3),
            header_url="", show_storage=False, is_single_depot=False,
            missing_hubcap_depots={"1004": "no key"},
            missing_depots_info={"1004": {"name": "Missing DLC"}},
            branch="public", branches={"public": {}},
            current_build_id="777",
        )
        check(getattr(dlg3, "_require_proxy", None) is False, "default flag is False (legacy)")
        check(len(artwork_starts) >= 1, "legacy: artwork fetcher started")
        check(len(edition_threads) >= 1 and edition_threads[0].started,
              "legacy: edition prefetch thread started")
        check(len(py_threads) >= 1 and all(t.started for t in py_threads),
              "legacy: enrichment/contents worker threads started")
        build_dlg_constructions.clear()
        dlg3._on_builds_clicked()
        check(len(build_dlg_constructions) == 1,
              "legacy: Builds button launches the build browser as before")

        _mig_calls2 = {"can_use": 0, "plan": 0, "migrate": 0}

        def _can_use2(*a, **kw):
            _mig_calls2["can_use"] += 1
            return True, ""

        def _plan2(*a, **kw):
            _mig_calls2["plan"] += 1
            return types.SimpleNamespace(eligible_games=[{}], skipped_games=[])

        def _migrate2(*a, **kw):
            _mig_calls2["migrate"] += 1
            return {"success": True}

        dlg3.get_selected_depots = lambda: ["1000"]
        dlg3.get_selected_dlc_data = lambda: {}
        with patch("utils.plugin_games.can_use_atom_mode", _can_use2), \
             patch("utils.atom_migration_plan.build_migration_plan", _plan2), \
             patch("utils.plugin_games.migrate_game_to_atom", _migrate2), \
             patch("ui.dialogs.themed_message_box.ThemedMessageBox", FakeTMB):
            dlg3._handle_move_to_atom_clicked()
        check(_mig_calls2["can_use"] == 1 and _mig_calls2["plan"] == 1
              and _mig_calls2["migrate"] == 0,
              "legacy: migration handler proceeds to plan/question (declined there)")
        dlg3.close()

        print("=== flagged release-state scheduler never starts (cold catalog) ===")
        _apply_mask_keys(True, True, True, True)
        reset()
        dlg4 = DepotSelectionDialog(
            "2185060", "Flagged DLC", _generic_depots(2),
            header_url="", show_storage=False, is_single_depot=False,
            dlc_catalog={"5555": "Some DLC"},
            branch="public", branches={"public": {}},
            current_build_id="1", require_proxy=True,
        )
        check(transports["release_states"].calls == [],
              "release-state: resolver never called under required route")
        check(not py_threads, "release-state: no worker thread started")
        check(not getattr(dlg4, "_release_check_started", False),
              "release-state: scheduler not marked started (local cached UI retained)")
        dlg4.close()
        _apply_mask_keys()

        print("=== unflagged release-state scheduler starts as before ===")
        reset()
        dlg5 = DepotSelectionDialog(
            "2185060", "Legacy DLC", _generic_depots(2),
            header_url="", show_storage=False, is_single_depot=False,
            dlc_catalog={"5555": "Some DLC"},
            branch="public", branches={"public": {}},
            current_build_id="1",
        )
        check(getattr(dlg5, "_release_check_started", False) is True,
              "legacy: release-state scheduler started")
        check(len(py_threads) >= 1,
              "legacy: release-state worker thread created (target stubbed by fake)")
        dlg5.close()

        print("=== flagged branch requires a usable local GID for the target branch ===")

        def _branch_case(manifests_entry):
            depots = {
                "10": {"desc": "Depot 10", "manifests": manifests_entry},
                "11": {"desc": "Depot 11", "manifests": manifests_entry},
            }
            d = DepotSelectionDialog(
                "2185060", "Branch Game", depots,
                header_url="", show_storage=False, is_single_depot=False,
                branch="public",
                branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
                current_build_id="100", require_proxy=True,
            )
            transports["pics"].calls.clear()
            warnings.clear()
            d._on_branch_changed("public_beta")
            state = (d.branch, d.current_build_id, d._is_build_pinned,
                     dict(d._manifest_overrides), transports["pics"].calls.copy())
            d.close()
            return state

        for label, entry in [
            ("public-only gid", {"public": {"gid": "999"}}),
            ("zero gid", {"public_beta": {"gid": "0"}}),
            ("malformed gid", {"public_beta": {"gid": "abc"}}),
            ("empty gid", {"public_beta": {"gid": ""}}),
            ("empty manifests map", {}),
            ("overflow gid", {"public_beta": {"gid": "18446744073709551616"}}),
            ("bool gid", {"public_beta": {"gid": True}}),
        ]:
            branch_v, bid_v, pin_v, overrides_v, pics_calls = _branch_case(entry)
            check(branch_v == "public" and bid_v == "100" and pin_v is False
                  and overrides_v == {} and pics_calls == [],
                  f"branch refuses {label}: branch/build/pin/overrides unchanged, zero PICS")

        branch_v, bid_v, pin_v, overrides_v, pics_calls = _branch_case(
            {"public_beta": {"gid": "888"}})
        check(branch_v == "public_beta" and overrides_v.get("10") == "888"
              and pics_calls == [],
              "branch allows usable local beta GID (overrides applied, zero PICS)")

        branch_v, bid_v, pin_v, overrides_v, pics_calls = _branch_case(
            {"public_beta": {"gid": "18446744073709551615"}})
        check(branch_v == "public_beta"
              and overrides_v.get("10") == "18446744073709551615"
              and pics_calls == [],
              "branch allows max-uint64 GID (boundary accepted, zero PICS)")

        print("=== branch validated map: mixed checked valid+invalid / accept revalidation ===")
        from PyQt6.QtCore import Qt as _Qt2

        def _set_checked(dlg_, ids):
            dlg_.table_widget.blockSignals(True)
            try:
                for row in range(dlg_.table_widget.rowCount()):
                    item = dlg_.table_widget.item(row, 0)
                    if item is None:
                        continue
                    did = str(item.data(0x100))
                    item.setCheckState(
                        _Qt2.CheckState.Checked if did in ids else _Qt2.CheckState.Unchecked)
            finally:
                dlg_.table_widget.blockSignals(False)

        _mixed_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public": {"gid": "999"}}},
        }
        dlgm = DepotSelectionDialog(
            "2185060", "Mixed Game", _mixed_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="100", require_proxy=True,
        )
        _set_checked(dlgm, {"10", "11"})
        transports["pics"].calls.clear()
        warnings.clear()
        dlgm._on_branch_changed("public_beta")
        check(dlgm.branch == "public" and dlgm.current_build_id == "100"
              and dlgm._is_build_pinned is False and dlgm._manifest_overrides == {}
              and dlgm.depots["10"].get("manifest_id") == "111"
              and dlgm.depots["11"].get("manifest_id") == "222"
              and transports["pics"].calls == []
              and dlgm.get_selected_depots() == ["10", "11"],
              "mixed checked: refuses full change, zero PICS, no old-GID fallback, selection intact")

        _set_checked(dlgm, {"10"})
        transports["pics"].calls.clear()
        dlgm._on_branch_changed("public_beta")
        check(dlgm.branch == "public_beta" and dlgm._manifest_overrides == {"10": "888"}
              and dlgm.depots["10"].get("manifest_id") == "888"
              and dlgm.depots["11"].get("manifest_id") == "222"
              and transports["pics"].calls == [],
              "checked-valid + unchecked-unsupported: allowed, map contains ONLY validated")

        _set_checked(dlgm, {"10", "11"})
        warnings.clear()
        transports["generate"].calls.clear()
        import ui.dialogs.depot_selection._mixins.metadata as _metadata_mod2
        with patch.object(_metadata_mod2, "ThemedMessageBox", FakeTMB):
            dlgm.accept()
        check(any("Branch Manifests Unavailable" in t for t, _ in warnings)
              and transports["generate"].calls == [] and dlgm.result() == 0
              and dlgm.get_selected_depots() == ["10", "11"],
              "checking unsupported after branch change: accept refuses, zero generation, selection intact")
        dlgm.close()

        print("=== single-depot branch GID boundary variants ===")
        for _label, _gid, _allowed in [
            ("max uint64", "18446744073709551615", True),
            ("overflow", "18446744073709551616", False),
            ("bad string", "bad", False),
        ]:
            _sdepots = {"10": {"desc": "Depot 10",
                               "manifests": {"public_beta": {"gid": _gid}}}}
            _sd = DepotSelectionDialog(
                "730", "Single Branch", _sdepots,
                show_storage=False, is_single_depot=True,
                branch="public",
                branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
                current_build_id="100", require_proxy=True,
            )
            transports["pics"].calls.clear()
            warnings.clear()
            _sd._on_branch_changed("public_beta")
            if _allowed:
                check(_sd.branch == "public_beta"
                      and _sd._manifest_overrides.get("10") == _gid
                      and transports["pics"].calls == [],
                      f"single {_label}: allowed with exact validated map, zero PICS")
            else:
                check(_sd.branch == "public" and _sd._manifest_overrides == {}
                      and transports["pics"].calls == [],
                      f"single {_label}: refused, state unchanged, zero PICS")
            _sd.close()

        print("=== branch all-valid map: later-checked valid depot already targeted ===")
        _two_valid = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public": {"gid": "111"},
                                 "public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public": {"gid": "222"},
                                 "public_beta": {"gid": "999"}}},
        }
        dlgf = DepotSelectionDialog(
            "2185060", "Two Valid", _two_valid,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="100", require_proxy=True,
        )
        _set_checked(dlgf, {"10"})
        transports["pics"].calls.clear()
        dlgf._on_branch_changed("public_beta")
        check(dlgf.branch == "public_beta"
              and dlgf._manifest_overrides == {"10": "888", "11": "999"}
              and dlgf.depots["10"].get("manifest_id") == "888"
              and dlgf.depots["11"].get("manifest_id") == "999"
              and transports["pics"].calls == [],
              "only A checked at change: all-valid map applied (B targeted too), zero PICS")
        _set_checked(dlgf, {"10", "11"})
        transports["generate"].calls.clear()
        import ui.dialogs.depot_selection._mixins.metadata as _metadata_mod3
        with patch.object(_metadata_mod3, "ThemedMessageBox", FakeTMB):
            dlgf.accept()
        check(dlgf.result() == 1 and dlgf.get_manifest_overrides() == {"10": "888", "11": "999"}
              and transports["generate"].calls == [],
              "B checked after change: accept passes with beta GIDs for both (no old-GID fallback)")
        dlgf.close()

        print("=== single: unchecked at change, checked at OK, already targeted ===")
        _sdepots2 = {"10": {"desc": "Depot 10", "manifest_id": "111",
                            "manifests": {"public": {"gid": "111"},
                                          "public_beta": {"gid": "18446744073709551615"}}}}
        _sd2 = DepotSelectionDialog(
            "730", "Single TwoValid", _sdepots2,
            show_storage=False, is_single_depot=True,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="100", require_proxy=True,
        )
        _sd2.depot_checkbox.setChecked(False)
        transports["pics"].calls.clear()
        _sd2._on_branch_changed("public_beta")
        check(_sd2.branch == "public_beta"
              and _sd2._manifest_overrides.get("10") == "18446744073709551615"
              and _sd2.single_depot_data.get("manifest_id") == "18446744073709551615"
              and transports["pics"].calls == [],
              "single unchecked at change: all-valid map applied, zero PICS")
        _sd2.depot_checkbox.setChecked(True)
        _sd2._on_ok_clicked()
        check(_sd2.result() == 1
              and _sd2._manifest_overrides.get("10") == "18446744073709551615",
              "single checked after change: OK accepts with beta GID targeted")
        _sd2.close()

        print("=== real SmartUpdateTask payload -> carrier -> real dialog accept ===")
        import core.tasks.smart_update_task as smart_mod_p
        from ui.dialogs.library.actions import _job_manifest_targets

        _smart_settings = types.SimpleNamespace(
            value=lambda k, d=None, type=None: True if k in (
                "enable_stealth_proxy", "stealth_mask_cdn",
                "stealth_mask_live_api", "stealth_mask_third_party",
            ) else d,
            setValue=lambda *a: None,
        )
        _smart_pics = _Recorder(result={
            "name": "Smart Game", "installdir": "SmartGame", "buildid": "777",
            "depots": {
                "10": {"manifests": {"public": {"gid": "888", "size": "10"}}},
                "11": {"manifests": {"public": {"gid": "999", "size": "10"}}},
            }})
        _smart_gen = _Recorder(fn=lambda d, g, **kw: (_make_manifest_bytes(int(d), int(g)), None))
        _smart_mgr_calls = []

        class _SmartMgr:
            def stop(self):
                _smart_mgr_calls.append(1)

        from managers.depot_key_manager import DepotKeyManager as _RealDKM

        _smart_key = "a1b2c3d4e5f6a7b8" * 4
        _RealDKM().save_depot_keys("42", {"10": _smart_key, "11": _smart_key})
        _finished_payloads = []
        _smart_zip = Path(tempfile.mkdtemp(dir=_TMP)) / "bundle.zip"
        _smart_task = smart_mod_p.SmartUpdateTask(
            "42", "Smart Game", branch="public", require_proxy=True)
        _smart_task.finished.connect(_finished_payloads.append)
        import ui.dialogs.depot_selection._mixins.metadata as _metadata_mod_p

        with ExitStack() as _sk_stack:
            _sk_stack.enter_context(patch(
                "utils.kuroko.resolve_stealth_proxy_url",
                lambda *a, **kw: ("socks5h://127.0.0.1:1080", _SmartMgr())))
            _sk_stack.enter_context(patch(
                "utils.kuroko.ensure_stealth_started", lambda **kw: None))
            _sk_stack.enter_context(patch.object(
                smart_mod_p, "get_depot_info_from_api", _smart_pics))
            _sk_stack.enter_context(patch.object(
                smart_mod_p, "get_settings", lambda: _smart_settings))
            _sk_stack.enter_context(patch.object(
                smart_mod_p.morrenus_api, "generate_single_manifest", _smart_gen))
            _sk_stack.enter_context(patch.object(
                smart_mod_p.morrenus_api, "get_manifest_zip_path",
                lambda *a, **kw: _smart_zip))
            _smart_task.run()
        check(len(_finished_payloads) == 1, "SmartUpdateTask produced its assembled payload")
        _payload = _finished_payloads[0] if _finished_payloads else {}
        check(set(_payload.get("depots", {}).get("10", {})) <= {"key", "desc", "size", "oslist"},
              "SmartUpdate rows are keys/display only (no per-row GIDs)")
        check(_payload.get("manifests") == {"10": "888", "11": "999"}
              and _payload.get("_live_gids") == {"10": "888", "11": "999"},
              "SmartUpdate GIDs live in top-level manifests/_live_gids")

        _mt = _job_manifest_targets(_payload, _payload)
        check(_mt == {"branch": "public", "build_id": "777",
                      "targets": {"10": "888", "11": "999"},
                      "require_proxy": True, "pinned": False},
              "actions carrier builds the full canonical snapshot contract")
        _smart_dlg = DepotSelectionDialog(
            "42", _payload.get("game_name", "Smart Game"), _payload.get("depots") or {},
            header_url="", show_storage=False, is_single_depot=False,
            branch=_payload.get("branch") or "public",
            current_build_id=str(_payload.get("buildid") or ""),
            require_proxy=True, manifest_targets=_mt,
        )
        _set_checked(_smart_dlg, {"10", "11"})
        transports["generate"].calls.clear()
        with patch.object(_metadata_mod_p, "ThemedMessageBox", FakeTMB):
            _smart_dlg.accept()
        check(_smart_dlg.result() == 1, "smart payload dialog: required accept succeeds")
        check(_smart_dlg.get_manifest_overrides() == {"10": "888", "11": "999"},
              "smart payload dialog: queue overrides are exactly the job target GIDs")
        check(transports["generate"].calls == [],
              "smart payload dialog: zero generation during accept")
        _smart_dlg.close()

        print("=== executable guard adds depot: final validation includes it ===")
        import ui.dialogs.depot_selection._mixins.executable as _exe_mod
        import ui.dialogs.depot_selection.executable_probe as _exe_probe

        class _ExeTMB:
            class StandardButton:
                Yes = 1
                No = 2
                Ignore = 4
                Cancel = 8

            @staticmethod
            def warning(parent, title, text, *a, **kw):
                warnings.append((title, text))
                return _ExeTMB.StandardButton.Yes

        def _exe_case(*, job_targets):
            _cfg_file = Path(tempfile.mkdtemp(dir=_TMP)) / "config.yaml"
            _cfg_file.write_text("Plugins: yes\n")
            _inject_calls = []
            _depots = {
                "10": {"desc": "Depot 10", "key": _smart_key, "dlcappid": "43"},
                "11": {"desc": "Depot 11", "key": _smart_key},
            }
            _d = DepotSelectionDialog(
                "42", "Exe Game", _depots,
                header_url="", show_storage=False, is_single_depot=False,
                dlc_catalog={"43": "Some DLC"},
                branch="public", branches={"public": {"buildid": "100"}},
                current_build_id="100", require_proxy=True,
                manifest_targets={"branch": "public", "build_id": "100",
                                  "targets": job_targets,
                                  "require_proxy": True, "pinned": False},
            )
            _set_checked(_d, {"10"})
            warnings.clear()
            with patch.object(_exe_mod, "ThemedMessageBox", _ExeTMB), \
                 patch.object(_metadata_mod_p, "ThemedMessageBox", FakeTMB), \
                 patch.object(_exe_probe, "launch_executable", lambda *a: "game.exe"), \
                 patch.object(_exe_probe, "executable_filename", lambda n: "game.exe"), \
                 patch.object(_exe_probe, "depot_with_executable", lambda *a: "11"), \
                 patch("utils.yaml.dlc.add_dlc_data_batch",
                       lambda *a, **kw: _inject_calls.append((a, kw))), \
                 patch("utils.yaml_config_manager.get_user_config_path",
                       lambda: _cfg_file):
                _d.accept()
            return {"dlg": _d, "inject": _inject_calls}

        _exe_ok = _exe_case(job_targets={"10": "111", "11": "222"})
        check(_exe_ok["dlg"].result() == 1
              and _exe_ok["dlg"].get_manifest_overrides() == {"10": "111", "11": "222"},
              "executable guard adds valid B: final map committed for both, accepted")
        check(len(_exe_ok["inject"]) == 1, "executable valid case: DLC injection proceeded after validation")
        _exe_ok["dlg"].close()

        _exe_bad = _exe_case(job_targets={"10": "111"})
        check(_exe_bad["dlg"].result() == 0
              and _exe_bad["inject"] == []
              and _exe_bad["dlg"]._manifest_overrides == {},
              "executable guard adds invalid B: refuse before config side effects, no commit")
        _exe_bad["dlg"].close()

        print("=== branch roundtrip public->beta->public uses captured baseline ===")
        _rt_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public_beta": {"gid": "999"}}},
        }
        _rtd = DepotSelectionDialog(
            "2185060", "Roundtrip", _rt_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="100", require_proxy=True,
        )
        _set_checked(_rtd, {"10", "11"})
        transports["pics"].calls.clear()
        _rtd._on_branch_changed("public_beta")
        check(_rtd.branch == "public_beta"
              and _rtd._manifest_overrides == {"10": "888", "11": "999"}
              and _rtd.depots["10"].get("manifest_id") == "888"
              and _rtd.depots["11"].get("manifest_id") == "999"
              and transports["pics"].calls == [],
              "roundtrip leg1: beta applied from validated map, zero PICS")
        _rtd._on_branch_changed("public")
        check(_rtd.branch == "public"
              and _rtd.depots["10"].get("manifest_id") == "111"
              and _rtd.depots["11"].get("manifest_id") == "222"
              and _rtd._manifest_overrides == {"10": "111", "11": "222"}
              and transports["pics"].calls == [],
              "roundtrip leg2: public restored from captured baseline (never beta-mutated ID)")
        _rtd.close()

        print("=== initial-beta with no public map: public switch refuses ===")
        _ib_depots = {
            "10": {"name": "Content 10", "desc": "Depot 10", "size": 1024,
                   "oslist": "all", "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"name": "Content 11", "desc": "Depot 11", "size": 1024,
                   "oslist": "all", "manifests": {"public_beta": {"gid": "999"}}},
        }
        _ibd = DepotSelectionDialog(
            "2185060", "Initial Beta", _ib_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public_beta",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="200", require_proxy=True,
        )
        _set_checked(_ibd, {"10", "11"})
        transports["pics"].calls.clear()
        warnings.clear()
        _ibd._on_branch_changed("public")
        check(_ibd.branch == "public_beta" and _ibd.current_build_id == "200"
              and transports["pics"].calls == []
              and any("Branch Change Unavailable" in t for t, _ in warnings),
              "initial-beta no-public-map: public switch refuses (no invented public GID)")
        _ibd.close()

        print("=== required branch change with unknown branch build ID refuses ===")
        _ub_depots = {
            "10": {"desc": "Depot 10", "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifests": {"public_beta": {"gid": "999"}}},
        }
        _ubd = DepotSelectionDialog(
            "2185060", "Unknown Bid", _ub_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {}},
            current_build_id="100", require_proxy=True,
        )
        _set_checked(_ubd, {"10", "11"})
        transports["pics"].calls.clear()
        warnings.clear()
        _ub_state = (_ubd.branch, _ubd.current_build_id, _ubd._selected_build_id,
                     _ubd._is_build_pinned, dict(_ubd._manifest_overrides),
                     _ubd.depots["10"].get("manifest_id"))
        _ubd._on_branch_changed("public_beta")
        check((_ubd.branch, _ubd.current_build_id, _ubd._selected_build_id,
               _ubd._is_build_pinned, dict(_ubd._manifest_overrides),
               _ubd.depots["10"].get("manifest_id")) == _ub_state
              and transports["pics"].calls == []
              and any("build ID" in txt for _t, txt in warnings),
              "unknown branch build ID: refuse before mutation (old bid never presented as new pin)")
        _ubd.close()

        print("=== nonpublic SmartUpdate payload: beta keys-only rows accept exact beta GIDs ===")
        _smart_pics_beta = _Recorder(result={
            "name": "Beta Game", "installdir": "BetaGame", "buildid": "101",
            "branches": {"public": {"buildid": "101"}, "public_beta": {"buildid": "202"}},
            "depots": {
                "10": {"manifests": {"public_beta": {"gid": "888", "size": "10"}}},
                "11": {"manifests": {"public_beta": {"gid": "999", "size": "10"}}},
            }})
        _beta_payloads = []
        _beta_task = smart_mod_p.SmartUpdateTask(
            "42", "Beta Game", branch="public_beta", require_proxy=True)
        _beta_task.finished.connect(_beta_payloads.append)
        _beta_zip = Path(tempfile.mkdtemp(dir=_TMP)) / "beta-bundle.zip"
        with ExitStack() as _bk_stack:
            _bk_stack.enter_context(patch(
                "utils.kuroko.resolve_stealth_proxy_url",
                lambda *a, **kw: ("socks5h://127.0.0.1:1080", _SmartMgr())))
            _bk_stack.enter_context(patch(
                "utils.kuroko.ensure_stealth_started", lambda **kw: None))
            _bk_stack.enter_context(patch.object(
                smart_mod_p, "get_depot_info_from_api", _smart_pics_beta))
            _bk_stack.enter_context(patch.object(
                smart_mod_p, "get_settings", lambda: _smart_settings))
            _bk_stack.enter_context(patch.object(
                smart_mod_p.morrenus_api, "generate_single_manifest", _smart_gen))
            _bk_stack.enter_context(patch.object(
                smart_mod_p.morrenus_api, "get_manifest_zip_path",
                lambda *a, **kw: _beta_zip))
            _beta_task.run()
        check(len(_beta_payloads) == 1 and _beta_payloads[0].get("branch") == "public_beta"
              and _beta_payloads[0].get("buildid") == "202",
              "beta SmartTask payload carries branch beta + build 202")
        _beta_payload = _beta_payloads[0] if _beta_payloads else {}
        _beta_mt = _job_manifest_targets(_beta_payload, _beta_payload)
        check(_beta_mt == {"branch": "public_beta", "build_id": "202",
                           "targets": {"10": "888", "11": "999"},
                           "require_proxy": True, "pinned": False},
              "carrier snapshot tags the beta job branch (full canonical shape)")
        _beta_dlg = DepotSelectionDialog(
            "42", _beta_payload.get("game_name", "Beta Game"), _beta_payload.get("depots") or {},
            header_url="", show_storage=False, is_single_depot=False,
            branch=_beta_mt["branch"],
            branches=_beta_payload.get("branches"),
            current_build_id=str(_beta_payload.get("buildid") or ""),
            require_proxy=True, manifest_targets=_beta_mt,
        )
        check(_beta_dlg.get_selected_branch() == "public_beta"
              and _beta_dlg.current_build_id == "202",
              "dialog initial branch/build forwarded from the same snapshot")
        _set_checked(_beta_dlg, {"10", "11"})
        transports["pics"].calls.clear()
        transports["generate"].calls.clear()
        with patch.object(_metadata_mod_p, "ThemedMessageBox", FakeTMB):
            _beta_dlg.accept()
        check(_beta_dlg.result() == 1
              and _beta_dlg.get_manifest_overrides() == {"10": "888", "11": "999"}
              and transports["pics"].calls == [] and transports["generate"].calls == [],
              "beta keys-only payload: accept commits exact beta GIDs, zero network")
        _beta_dlg.close()

        print("=== single roundtrip + unknown build ID ===")
        _srt_depots = {"10": {"desc": "Depot 10", "manifest_id": "111",
                              "manifests": {"public_beta": {"gid": "888"}}}}
        _srt = DepotSelectionDialog(
            "730", "Single Roundtrip", _srt_depots,
            show_storage=False, is_single_depot=True,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
            current_build_id="100", require_proxy=True,
        )
        transports["pics"].calls.clear()
        _srt._on_branch_changed("public_beta")
        _srt_mid = (_srt.branch, _srt.single_depot_data.get("manifest_id"))
        _srt._on_branch_changed("public")
        check(_srt_mid == ("public_beta", "888")
              and _srt.branch == "public"
              and _srt.single_depot_data.get("manifest_id") == "111"
              and transports["pics"].calls == [],
              "single roundtrip: beta applied then public baseline 111 restored, zero PICS")
        _srt.close()

        _sub_depots = {"10": {"desc": "Depot 10",
                              "manifests": {"public_beta": {"gid": "888"}}}}
        _sub = DepotSelectionDialog(
            "730", "Single Unknown Bid", _sub_depots,
            show_storage=False, is_single_depot=True,
            branch="public",
            branches={"public": {"buildid": "100"}, "public_beta": {}},
            current_build_id="100", require_proxy=True,
        )
        transports["pics"].calls.clear()
        warnings.clear()
        _sub._on_branch_changed("public_beta")
        check(_sub.branch == "public" and _sub.current_build_id == "100"
              and transports["pics"].calls == []
              and any("build ID" in txt for _t, txt in warnings),
              "single unknown build ID: refuse untouched, zero PICS")
        _sub.close()

        _beta_single_depots = {"10": (_beta_payload.get("depots") or {}).get("10", {})}
        _beta_single_mt = {"branch": "public_beta", "build_id": "202",
                           "targets": {"10": "888"},
                           "require_proxy": True, "pinned": False}
        _beta_single = DepotSelectionDialog(
            "42", "Beta Single", _beta_single_depots,
            show_storage=False, is_single_depot=True,
            branch=_beta_single_mt["branch"],
            current_build_id=str(_beta_payload.get("buildid") or ""),
            selected_depots=["10"],
            require_proxy=True, manifest_targets=_beta_single_mt,
        )
        check(isinstance(_beta_single, SingleDepotSelectionDialog)
              and _beta_single.get_selected_branch() == "public_beta",
              "single beta payload: factory route + initial branch beta")
        _beta_single._on_ok_clicked()
        check(_beta_single.result() == 1
              and _beta_single.get_manifest_overrides() == {"10": "888"},
              "single beta payload: OK commits exact beta GID")
        _beta_single.close()


        print("=== authoritative identity: old-build targets never stamp a new build ===")

        def _identity_case(*, snapshot, apply_patch):
            _depots = {
                "10": {"desc": "Depot 10", "manifest_id": "111",
                       "manifests": {"public": {"gid": "111"}}},
                "11": {"desc": "Depot 11", "manifest_id": "222",
                       "manifests": {"public": {"gid": "222"}}},
            }
            _d = DepotSelectionDialog(
                "2185060", "Identity", _depots,
                header_url="", show_storage=False, is_single_depot=False,
                branch="public", branches={"public": {"buildid": "101"}},
                current_build_id="101", require_proxy=True,
                manifest_targets=snapshot,
            )
            _set_checked(_d, {"10", "11"})
            if apply_patch:
                _d._apply_build_selection("202", apply_patch)
            warnings.clear()
            transports["generate"].calls.clear()
            import ui.dialogs.depot_selection._mixins.metadata as _md_id
            with patch.object(_md_id, "ThemedMessageBox", FakeTMB):
                _d.accept()
            _out = {"result": _d.result(), "overrides": dict(_d._manifest_overrides),
                    "gen": list(transports["generate"].calls),
                    "warnings": list(warnings), "build": _d.get_selected_build()}
            _d.close()
            return _out

        _snap101 = {"branch": "public", "build_id": "101",
                    "targets": {"10": "111", "11": "222"},
                    "require_proxy": True, "pinned": False}
        _out = _identity_case(
            snapshot=_snap101,
            apply_patch={"10": {"manifest_id": "888"}})
        check(_out["result"] == 0 and _out["overrides"] == {"10": "888"}
              and _out["gen"] == []
              and any("Branch Manifests Unavailable" in t for t, _ in _out["warnings"]),
              "job101 B222 must not stamp build202: refuse, overrides unchanged, zero gen")

        _snap202a = {"branch": "public", "build_id": "202",
                     "targets": {"10": "888"},
                     "require_proxy": True, "pinned": False}
        _out = _identity_case(
            snapshot=_snap202a,
            apply_patch={"10": {"manifest_id": "888"}})
        check(_out["result"] == 0 and _out["overrides"] == {"10": "888"}
              and _out["gen"] == [],
              "snapshot202 A-only: checked B absent authoritative target refuses (no row fallback)")

        _out = _identity_case(
            snapshot=_snap101,
            apply_patch={"10": {"manifest_id": "888"}, "11": {"manifest_id": "999"}})
        check(_out["result"] == 1 and _out["overrides"] == {"10": "888", "11": "999"}
              and _out["build"] == "202",
              "full historical overrides cover both: accept stamps exact 202 targets")

        print("=== public roundtrip restores snapshot build, not stale branches bid ===")
        _rt2_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public_beta": {"gid": "999"}}},
        }
        _rt2 = DepotSelectionDialog(
            "2185060", "Roundtrip202", _rt2_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "101"}, "public_beta": {"buildid": "303"}},
            current_build_id="202", require_proxy=True,
            manifest_targets={"branch": "public", "build_id": "202",
                              "targets": {"10": "111", "11": "222"},
                              "require_proxy": True, "pinned": False},
        )
        _set_checked(_rt2, {"10", "11"})
        transports["pics"].calls.clear()
        _rt2._on_branch_changed("public_beta")
        _rt2_mid = (_rt2.current_build_id, _rt2.depots["10"].get("manifest_id"))
        _rt2._on_branch_changed("public")
        check(_rt2_mid == ("303", "888") and _rt2.current_build_id == "202"
              and _rt2._selected_build_id == "202"
              and _rt2.depots["10"].get("manifest_id") == "111"
              and _rt2.depots["11"].get("manifest_id") == "222"
              and transports["pics"].calls == [],
              "return to initial public restores snapshot build 202 + baseline GIDs (not stale 101)")
        _rt2.close()

        print("=== canonical snapshot: pinned + require consumed from the 5-field tuple ===")
        _pin_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public": {"gid": "111"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public": {"gid": "222"}}},
        }
        _snap_pin = {"branch": "public", "build_id": "202",
                     "targets": {"10": "111", "11": "222"},
                     "require_proxy": True, "pinned": True}

        def _pinned_case(*, unpin):
            _d = DepotSelectionDialog(
                "2185060", "Pinned Job", dict(_pin_depots),
                header_url="", show_storage=False, is_single_depot=False,
                branch="public", branches={"public": {"buildid": "202"}},
                current_build_id="202", require_proxy=False,
                manifest_targets=dict(_snap_pin),
            )
            _init_pin = _d.is_build_pinned()
            _init_req = _d._require_proxy
            if unpin:
                _d._apply_build_selection("202", {})
            _set_checked(_d, {"10", "11"})
            transports["generate"].calls.clear()
            import ui.dialogs.depot_selection._mixins.metadata as _md_pin
            with patch.object(_md_pin, "ThemedMessageBox", FakeTMB):
                _d.accept()
            _snap = _d.get_accepted_selection()
            _d.close()
            return _init_pin, _init_req, _snap

        _ip, _ir, _snap = _pinned_case(unpin=False)
        check(_ip is True and _ir is True,
              "ctor require=False + canonical require/pinned True: both consumed at init")
        check(_snap is not None and _snap.get("pinned") is True
              and _snap.get("build_id") == "202"
              and _snap.get("targets") == {"10": "111", "11": "222"}
              and _snap.get("require_proxy") is True,
              "no user change: accepted snapshot keeps pinned202 (no silent unpin)")

        _ip, _ir, _snap = _pinned_case(unpin=True)
        check(_snap is not None and _snap.get("pinned") is False
              and _snap.get("build_id") == "202",
              "explicit unpin: accepted snapshot freezes pinned=False at build202")

        _legacy_flat = DepotSelectionDialog(
            "2185060", "Legacy Flat", dict(_pin_depots),
            header_url="", show_storage=False, is_single_depot=False,
            branch="public", branches={"public": {"buildid": "202"}},
            current_build_id="202", require_proxy=True,
            manifest_targets={"10": "111", "11": "222"},
        )
        check(_legacy_flat.is_build_pinned() is False,
              "legacy flat targets without pinned key: old default False preserved")
        _legacy_flat.close()

        _sd_pin = DepotSelectionDialog(
            "730", "Single Pinned",
            {"10": {"desc": "Depot 10", "manifest_id": "111",
                    "manifests": {"public": {"gid": "111"}}}},
            show_storage=False, is_single_depot=True,
            branch="public", branches={"public": {"buildid": "202"}},
            current_build_id="202", selected_depots=["10"],
            require_proxy=False,
            manifest_targets={"branch": "public", "build_id": "202",
                              "targets": {"10": "111"},
                              "require_proxy": True, "pinned": True},
        )
        check(isinstance(_sd_pin, SingleDepotSelectionDialog)
              and _sd_pin._require_proxy is True and _sd_pin.is_build_pinned() is True,
              "single: canonical require/pinned consumed at init (ctor False cannot weaken)")
        _sd_pin._on_ok_clicked()
        _sd_snap = _sd_pin.get_accepted_selection()
        check(_sd_snap is not None and _sd_snap.get("pinned") is True
              and _sd_snap.get("build_id") == "202"
              and _sd_snap.get("targets") == {"10": "111"},
              "single no-change: accepted snapshot keeps pinned202")
        _sd_pin.close()

        _sd_unpin = DepotSelectionDialog(
            "730", "Single Unpin",
            {"10": {"desc": "Depot 10", "manifest_id": "111",
                    "manifests": {"public": {"gid": "111"}}}},
            show_storage=False, is_single_depot=True,
            branch="public", branches={"public": {"buildid": "202"}},
            current_build_id="202", selected_depots=["10"],
            require_proxy=False,
            manifest_targets={"branch": "public", "build_id": "202",
                              "targets": {"10": "111"},
                              "require_proxy": True, "pinned": True},
        )
        _sd_unpin._apply_build_selection("202", {})
        _sd_unpin._on_ok_clicked()
        _sd_snap2 = _sd_unpin.get_accepted_selection()
        check(_sd_snap2 is not None and _sd_snap2.get("pinned") is False
              and _sd_snap2.get("build_id") == "202",
              "single explicit unpin: accepted snapshot freezes pinned=False")
        _sd_unpin.close()

        print("=== public roundtrip restores snapshot build, not stale branches bid ===")
        _rt2_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111",
                   "manifests": {"public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11", "manifest_id": "222",
                   "manifests": {"public_beta": {"gid": "999"}}},
        }
        _rt2 = DepotSelectionDialog(
            "2185060", "Roundtrip202", _rt2_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public",
            branches={"public": {"buildid": "101"}, "public_beta": {"buildid": "303"}},
            current_build_id="202", require_proxy=True,
            manifest_targets={"branch": "public", "build_id": "202",
                              "targets": {"10": "111", "11": "222"},
                              "require_proxy": True, "pinned": False},
        )
        _set_checked(_rt2, {"10", "11"})
        transports["pics"].calls.clear()
        _rt2._on_branch_changed("public_beta")
        _rt2_mid = (_rt2.current_build_id, _rt2.depots["10"].get("manifest_id"))
        _rt2._on_branch_changed("public")
        check(_rt2_mid == ("303", "888") and _rt2.current_build_id == "202"
              and _rt2._selected_build_id == "202"
              and _rt2.depots["10"].get("manifest_id") == "111"
              and _rt2.depots["11"].get("manifest_id") == "222"
              and _rt2._manifest_overrides == {"10": "111", "11": "222"}
              and transports["pics"].calls == [],
              "return to initial public restores snapshot build 202 + committed public map (not stale 101)")
        _rt2.close()

        print("=== initial beta -> public commits validated public map, accept exact ===")
        _ib2_depots = {
            "10": {"desc": "Depot 10",
                   "manifests": {"public": {"gid": "111"}, "public_beta": {"gid": "888"}}},
            "11": {"desc": "Depot 11",
                   "manifests": {"public": {"gid": "222"}, "public_beta": {"gid": "999"}}},
        }
        _ib2 = DepotSelectionDialog(
            "2185060", "Initial Beta Accept", _ib2_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public_beta",
            branches={"public": {"buildid": "101"}, "public_beta": {"buildid": "202"}},
            current_build_id="202", require_proxy=True,
            manifest_targets={"branch": "public_beta", "build_id": "202",
                              "targets": {"10": "888", "11": "999"},
                              "require_proxy": True, "pinned": False},
        )
        _set_checked(_ib2, {"10", "11"})
        transports["pics"].calls.clear()
        _ib2._on_branch_changed("public")
        check(_ib2.branch == "public" and _ib2.current_build_id == "101"
              and _ib2._manifest_overrides == {"10": "111", "11": "222"}
              and transports["pics"].calls == [],
              "beta->public: validated public map committed with public identity 101")
        transports["generate"].calls.clear()
        import ui.dialogs.depot_selection._mixins.metadata as _md_ib2
        with patch.object(_md_ib2, "ThemedMessageBox", FakeTMB):
            _ib2.accept()
        check(_ib2.result() == 1
              and _ib2.get_manifest_overrides() == {"10": "111", "11": "222"}
              and _ib2.get_selected_build() == "101"
              and transports["generate"].calls == [],
              "beta->public accept: exact public targets + build 101 (beta job map not reused)")
        _ib2.close()

        print("=== stealth masking categories: masked unflagged dialog skips silently ===")

        def _set_mask_keys(master=None, cdn=None, live=None, third=None):
            from utils.settings import get_settings as _gs

            _s = _gs()
            for _k, _v in (
                ("enable_stealth_proxy", master),
                ("stealth_mask_cdn", cdn),
                ("stealth_mask_live_api", live),
                ("stealth_mask_third_party", third),
            ):
                if _v is None:
                    try:
                        _s.remove(_k)
                    except Exception:
                        _s.setValue(_k, False)
                else:
                    _s.setValue(_k, _v)
            _s.sync()

        _set_mask_keys(True, True, True, True)
        try:
            reset()
            warnings.clear()
            _mdlg = DepotSelectionDialog(
                "2185060", "Masked Game", _generic_depots(3),
                header_url="", show_storage=False, is_single_depot=False,
                missing_hubcap_depots={"1004": "no key"},
                missing_depots_info={"1004": {"name": "Missing DLC"}},
                branch="public",
                branches={"public": {"buildid": "777"}, "public_beta": {"buildid": "888"}},
                current_build_id="777",
            )
            check(getattr(_mdlg, "_require_proxy", None) is False,
                  "masked unflagged: carrier flag stays False")
            check(not py_threads, "masked unflagged: no enrichment/contents worker threads started")
            check(not edition_threads, "masked unflagged: edition prefetch thread never started")
            check(not artwork_starts, "masked unflagged: artwork fetcher never started")
            check(all(not r.calls for r in transports.values()),
                  "masked unflagged: zero transport calls on open")
            transports["pics"].calls.clear()
            warnings.clear()
            _mdlg._on_branch_changed("public_beta")
            check(transports["pics"].calls == [] and _mdlg.branch == "public_beta",
                  "masked cat2: branch change proceeds locally, PICS skipped silently (no refusal)")
            check(not any("Branch Change Unavailable" in t for t, _ in warnings),
                  "masked cat2: no refusal warning on branch change")
            warnings.clear()
            build_dlg_constructions.clear()
            _mdlg._on_builds_clicked()
            check(not build_dlg_constructions
                  and any("Browse Builds Unavailable" in t for t, _ in warnings),
                  "masked cat3: Builds button refuses before launching build browser")
            dump_runner_calls.clear()
            _mdlg._on_select_files_clicked()
            check(not dump_runner_calls, "masked cat1: Browse Files refused before dump runner")
            _mdlg.close()

            print("=== stealth masking categories: masked Game Details panel starts no threads ===")
            reset()
            from ui.dialogs.game_details.depots_tab import build_depots_panel as _bdp_masked
            _fake_dialog_masked = _NS(
                appid="1435790",
                game_data={"appid": "1435790", "game_name": "Escape Sim",
                           "depots": {}, "dlcs": {}, "keys": {}},
                accent_color="#4CAF50",
            )
            _panel_masked = _bdp_masked(
                _fake_dialog_masked, mode="dlc_setup", require_proxy=False)
            _ctrl_masked = getattr(_panel_masked, "_depots_controller", None)
            check(_ctrl_masked is not None and not py_threads,
                  "masked panel: quota/background threads never started")
            check(_ctrl_masked is not None and hasattr(_ctrl_masked, "refetch_btn")
                  and not _ctrl_masked.refetch_btn.isEnabled(),
                  "masked panel: refetch button disabled")
            if _ctrl_masked is not None and hasattr(_ctrl_masked, "container"):
                _ctrl_masked.container.close()
        finally:
            _set_mask_keys()

        print("=== stealth masking categories: keys off keeps legacy thread starts ===")
        _set_mask_keys(True, False, False, False)
        try:
            reset()
            _udlg = DepotSelectionDialog(
                "2185060", "Unmasked Game", _generic_depots(3),
                header_url="", show_storage=False, is_single_depot=False,
                missing_hubcap_depots={"1004": "no key"},
                missing_depots_info={"1004": {"name": "Missing DLC"}},
                branch="public",
                branches={"public": {"buildid": "777"}, "public_beta": {"buildid": "888"}},
                current_build_id="777",
            )
            check(len(py_threads) >= 1,
                  "keys off (cat2/cat3 sites): enrichment/contents worker threads started")
            check(len(edition_threads) >= 1 and edition_threads[0].started,
                  "keys off (cat3 site): edition prefetch thread started")
            transports["pics"].calls.clear()
            _udlg._on_branch_changed("public_beta")
            check(len(transports["pics"].calls) >= 1,
                  "keys off (cat2 site): branch change performs the legacy PICS lookup")
            _udlg.close()
        finally:
            _set_mask_keys()

        print("=== stealth masking categories: flagged dialog with masks OFF runs legacy enrichment ===")
        _set_mask_keys(True, False, False, False)
        try:
            reset()
            warnings.clear()
            build_dlg_constructions.clear()
            _fdlg = DepotSelectionDialog(
                "2185060", "Flagged Unmasked", _generic_depots(3),
                header_url="", show_storage=False, is_single_depot=False,
                missing_hubcap_depots={"1004": "no key"},
                missing_depots_info={"1004": {"name": "Missing DLC"}},
                branch="public",
                branches={"public": {"buildid": "777"}, "public_beta": {"buildid": "888"}},
                current_build_id="777", require_proxy=True,
            )
            check(len(py_threads) >= 1,
                  "flagged + masks off: enrichment/contents worker threads started (legacy direct)")
            check(len(edition_threads) >= 1 and edition_threads[0].started,
                  "flagged + masks off: edition prefetch thread started (cat3 predicate only)")
            check(not artwork_starts,
                  "flagged + masks off: header fetch still cache-only (carrier kept at header)")
            _fdlg._on_builds_clicked()
            check(len(build_dlg_constructions) == 1,
                  "flagged + masks off: Builds launches browser (cat3 predicate only)")
            _fdlg.close()

            # Branch PICS fallthrough keeps its carrier term (S-adjacent
            # carve-out): with nothing checked, validation passes and the
            # branch applies locally, but the live PICS fetch stays gated.
            reset()
            _bfdlg = DepotSelectionDialog(
                "2185060", "Flagged Fallthrough", _generic_depots(2),
                header_url="", show_storage=False, is_single_depot=False,
                branch="public",
                branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
                current_build_id="100", require_proxy=True,
            )
            _set_checked(_bfdlg, set())
            transports["pics"].calls.clear()
            _bfdlg._on_branch_changed("public_beta")
            check(_bfdlg.branch == "public_beta" and transports["pics"].calls == [],
                  "flagged + live off: branch applies locally, fallthrough PICS carrier-gated (zero PICS)")
            _bfdlg.close()

            reset()
            _sbf = DepotSelectionDialog(
                "730", "Flagged Single Fallthrough", _generic_depots(1),
                show_storage=False, is_single_depot=True,
                branch="public",
                branches={"public": {"buildid": "100"}, "public_beta": {"buildid": "200"}},
                current_build_id="100", require_proxy=True,
            )
            _sbf.depot_checkbox.setChecked(False)
            transports["pics"].calls.clear()
            _sbf._on_branch_changed("public_beta")
            check(_sbf.branch == "public_beta" and transports["pics"].calls == [],
                  "single flagged + live off: fallthrough PICS carrier-gated (zero PICS)")
            _sbf.close()

            print("=== stealth masking categories: flagged panel with cat3 OFF starts threads ===")
            reset()
            from ui.dialogs.game_details.depots_tab import build_depots_panel as _bdp_off
            _panel_off = _bdp_off(
                _NS(
                    appid="1435790",
                    game_data={"appid": "1435790", "game_name": "Escape Sim",
                               "depots": {}, "dlcs": {}, "keys": {}},
                    accent_color="#4CAF50",
                ),
                mode="dlc_setup", require_proxy=True)
            _ctrl_off = getattr(_panel_off, "_depots_controller", None)
            check(_ctrl_off is not None and len(py_threads) >= 1,
                  "flagged panel + cat3 off: quota/background threads started (predicate only)")
            check(_ctrl_off is not None and hasattr(_ctrl_off, "refetch_btn")
                  and _ctrl_off.refetch_btn.isEnabled(),
                  "flagged panel + cat3 off: refetch enabled (predicate-only button)")
            if _ctrl_off is not None and hasattr(_ctrl_off, "container"):
                _ctrl_off.container.close()
        finally:
            _set_mask_keys()

        print("=== stealth masking categories: dispatch computation stamps routed accept ===")
        from utils.kuroko.categories import Category as _Cat, cdn_requires_route as _cdn_req

        class _MaskFS:
            def __init__(self, vals):
                self._v = dict(vals)

            def value(self, k, d=None, type=None):
                _raw = self._v.get(k, d)
                return bool(_raw) if type is bool else _raw

        _job_on = bool({}.get("_require_proxy")) or _cdn_req(
            settings=_MaskFS({"enable_stealth_proxy": True, "stealth_mask_cdn": True}))
        _job_off = bool({}.get("_require_proxy")) or _cdn_req(
            settings=_MaskFS({"enable_stealth_proxy": True, "stealth_mask_cdn": False}))
        check(_job_on is True and _job_off is False,
              "dispatch computation: carrier False + mask_cdn on routes, mask_cdn off does not")
        _stamp_depots = {
            "10": {"desc": "Depot 10", "manifest_id": "111"},
            "11": {"desc": "Depot 11", "manifest_id": "222"},
        }
        _stamp_dlg = DepotSelectionDialog(
            "2185060", "Stamp Game", _stamp_depots,
            header_url="", show_storage=False, is_single_depot=False,
            branch="public", branches={"public": {"buildid": "100"}},
            current_build_id="100", require_proxy=_job_on,
            manifest_targets={"branch": "public", "build_id": "100",
                              "targets": {"10": "111", "11": "222"},
                              "require_proxy": True, "pinned": False},
        )
        _set_checked(_stamp_dlg, {"10", "11"})
        transports["generate"].calls.clear()
        import ui.dialogs.depot_selection._mixins.metadata as _md_stamp
        with patch.object(_md_stamp, "ThemedMessageBox", FakeTMB):
            _stamp_dlg.accept()
        _stamp_snap = _stamp_dlg.get_accepted_selection()
        check(_stamp_dlg.result() == 1 and _stamp_snap is not None
              and _stamp_snap.get("require_proxy") is True
              and _stamp_snap.get("targets") == {"10": "111", "11": "222"}
              and transports["generate"].calls == [],
              "mask_cdn-derived flag: accept stamps routed with exact targets, zero generation")
        _stamp_dlg.close()

    print()
    if _failures:
        print(f"FAILED ({len(_failures)} of {PASSED + len(_failures)}):")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ALL DEPOT SELECTION PRIVACY TESTS PASSED ({PASSED} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
