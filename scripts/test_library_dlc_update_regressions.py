#!/usr/bin/env python3
"""Regression tests for update context, DLC routing, and locked storage."""
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from PyQt6.QtCore import Qt
from ui.dialogs.library.actions import LibraryActionsMixin
from ui.dialogs.storage_lock import resolve_locked_target


def _write_accela_marker(game_dir, appid):
    """Create the ACCELA metadata that proves *game_dir* belongs to *appid*."""
    meta_dir = Path(game_dir) / ".DepotDownloader"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "metadata.json").write_text(
        '{"appid": "%s", "game_name": "Test Game"}' % appid, encoding="utf-8"
    )
    return Path(game_dir)


class TestLibraryRegressions(unittest.TestCase):
    def test_smart_update_preserves_context_and_queues_download(self):
        host = MagicMock()
        host._smart_runners = {}
        host._smart_key_retry_apps = set()
        original = {"appid": "42", "update_status": "update_available",
                    "install_path": "/library/steamapps/common/game", "game_name": "Old"}
        assembled = {"appid": "42", "game_name": "Live", "zip_path": "/manifest.zip",
                     "_smart_update": True}
        with patch("core.tasks.smart_update_task.SmartUpdateTask") as task_cls, \
             patch("utils.main_thread.post_to_main_thread", side_effect=lambda f, *a: f(*a)):
            task = task_cls.return_value
            LibraryActionsMixin._handle_smart_update(host, "42", "Game", original, None, branch="public")
            callback = task.finished.connect.call_args.args[0]
            callback(assembled)
        path, merged, dialog = host._submit_job.call_args.args
        self.assertEqual(merged["install_path"], original["install_path"])
        self.assertEqual(merged["game_name"], "Live")
        host._active_fetches = set()
        host.main_window = MagicMock()
        LibraryActionsMixin._on_zip_parse_complete(host, merged, path, merged, dialog)
        metadata = host.main_window.job_queue.add_job.call_args.args[1]
        self.assertEqual(metadata["job_type"], "download")
        self.assertEqual(metadata["install_path"], original["install_path"])

    def _run_recommended_case(self, *, prompt, pin_game, cache_depots,
                              parsed_manifests=None, parsed_buildid="777"):
        import types as _types

        import ui.dialogs.library.actions as actions_mod

        pins = []
        warnings = []

        class _Settings:
            def value(self, key, default=None, type=None):  # noqa: A002
                return default

            def setValue(self, key, val):
                pins.append((key, val))

        settings = _Settings()
        cache_calls = []
        scraper_calls = []

        class _FakeCache:
            def get_build_depots(self, rec_bid):
                cache_calls.append(rec_bid)
                return dict(cache_depots)

        class _FakeScraper:
            def get_patch_depots(self, rec_bid):
                scraper_calls.append(rec_bid)
                return {}

        constructions = []
        applied = []

        class _FakeDlg:
            def __init__(self, *a, **kw):
                constructions.append(kw)
                self.depots = a[2] if len(a) > 2 else {}
                self._overrides = {}
                self._pinned = False

            def _apply_build_selection(self, bid, patch):
                applied.append((bid, patch))
                self._pinned = True
                self._overrides = {
                    str(k): (v.get("manifest_id") if isinstance(v, dict) else str(v))
                    for k, v in (patch or {}).items()
                }

            def exec(self):
                return 1

            def get_selected_depots(self):
                return ["10"]

            def get_selected_dlc_data(self):
                return {}

            def get_selected_storage(self):
                return None

            def is_build_pinned(self):
                return self._pinned

            def get_selected_build(self):
                return "555" if self._pinned else "777"

            def get_manifest_overrides(self):
                return dict(self._overrides)

            def get_accepted_selection(self):
                return {"branch": "public", "build_id": "777",
                        "targets": {"10": "999"},
                        "require_proxy": True, "pinned": False}

        class _FakeTMB:
            @staticmethod
            def warning(parent, title, text, *a, **kw):
                warnings.append((title, text))
                return None

        host = MagicMock()
        host._active_fetches = set()
        host.settings = settings
        host._resolve_depot_selection = lambda **kw: _types.SimpleNamespace(
            selected_depots=["10"], cached_selected=[],
            should_prompt=prompt, auto_skip=not prompt,
        )
        resets = []
        host._reset_smart_button = lambda dialog=None, app_id="": resets.append(app_id)

        parsed = {"appid": "42", "game_name": "G",
                  "depots": {"10": {"desc": "x"}}, "_smart_update": True,
                  "_require_proxy": True, "buildid": parsed_buildid,
                  "manifests": dict(parsed_manifests or {})}
        game = {"appid": "42", "game_name": "G", "_smart_update": True,
                "_recommended_build_id": "555", "branch": "public"}
        if pin_game:
            game["_pin_build"] = True

        with patch("ui.dialogs.depotselection.DepotSelectionDialog", _FakeDlg), \
             patch("utils.settings.get_settings", lambda: settings), \
             patch("core.steamdb_scraper.SteamDBBuildsCache", _FakeCache), \
             patch("core.steamdb_scraper.SteamDBScraper", _FakeScraper), \
             patch.object(actions_mod, "ThemedMessageBox", _FakeTMB), \
             patch.object(actions_mod, "save_depot_selection", lambda *a, **kw: None):
            LibraryActionsMixin._on_zip_parse_complete(
                host, parsed, "/tmp/x.zip", game, MagicMock())
        add_calls = host.main_window.job_queue.add_job.call_args_list
        return {"constructions": constructions, "applied": applied,
                "add_calls": add_calls, "pins": pins, "warnings": warnings,
                "cache_calls": cache_calls, "scraper_calls": scraper_calls,
                "resets": resets}

    def test_recommended_required_prompt_cache_miss_refuses_before_dialog(self):
        out = self._run_recommended_case(prompt=True, pin_game=False, cache_depots={})
        self.assertEqual(out["constructions"], [])
        self.assertEqual(out["add_calls"], [])
        self.assertEqual(out["pins"], [])
        self.assertEqual(out["scraper_calls"], [])
        self.assertEqual(len(out["cache_calls"]), 1)
        self.assertTrue(any("Recommended Build Unavailable" in t for t, _ in out["warnings"]))

    def test_recommended_required_autoskip_cache_miss_refuses_before_pin(self):
        out = self._run_recommended_case(prompt=False, pin_game=True, cache_depots={})
        self.assertEqual(out["constructions"], [])
        self.assertEqual(out["add_calls"], [], "auto-skip path must not queue a silent pin")
        self.assertEqual(out["pins"], [], "auto-skip path must not persist pin_build")
        self.assertEqual(out["scraper_calls"], [])

    def test_recommended_required_autoskip_valid_cache_pins_and_queues(self):
        cache = {"10": {"manifest_id": "999"}}
        out = self._run_recommended_case(prompt=False, pin_game=True, cache_depots=cache)
        self.assertEqual(len(out["add_calls"]), 1)
        metadata = out["add_calls"][0].args[1]
        self.assertTrue(metadata.get("pin_build"))
        self.assertEqual(metadata.get("pinned_build_id"), "555")
        # Canonical gid map (shared snapshot contract), not raw cache rows.
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "999"})
        self.assertIn(("pin_build/42", True), out["pins"])

    def test_recommended_required_prompt_valid_cache_applies_and_queues(self):
        cache = {"10": {"manifest_id": "999"}}
        out = self._run_recommended_case(prompt=True, pin_game=False, cache_depots=cache)
        self.assertEqual(len(out["constructions"]), 1)
        self.assertIs(out["constructions"][0].get("require_proxy"), True)
        self.assertEqual(out["constructions"][0].get("manifest_targets"),
                         {"branch": "public", "build_id": "777", "targets": {},
                          "require_proxy": True, "pinned": False})
        self.assertEqual(out["applied"], [("555", cache)])
        self.assertEqual(len(out["add_calls"]), 1)
        metadata = out["add_calls"][0].args[1]
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "999"})

    def test_required_autoskip_unknown_build_refuses_without_queue(self):
        out = self._run_recommended_case(
            prompt=False, pin_game=False, cache_depots={},
            parsed_manifests={"10": "999"}, parsed_buildid="")
        self.assertEqual(out["constructions"], [])
        self.assertEqual(out["add_calls"], [], "unknown build: no queue even with no modal")
        self.assertEqual(out["pins"], [])
        self.assertTrue(any("Build Identity Unavailable" in t for t, _ in out["warnings"]))

    def test_required_autoskip_valid202_freezes_and_queues_exact_map(self):
        out = self._run_recommended_case(
            prompt=False, pin_game=False, cache_depots={},
            parsed_manifests={"10": "999"}, parsed_buildid="202")
        self.assertEqual(out["constructions"], [], "no dialog on the remembered path")
        self.assertEqual(len(out["add_calls"]), 1)
        metadata = out["add_calls"][0].args[1]
        self.assertEqual(metadata.get("buildid"), "202")
        self.assertEqual(metadata.get("manifest_overrides"), {"10": "999"})
        self.assertEqual(metadata.get("_live_gids"), {"10": "999"})
        self.assertEqual(metadata.get("selected_depots_list"), ["10"])
        self.assertIs(metadata.get("_require_proxy"), True)
        self.assertEqual(metadata.get("_accepted_selection", {}).get("build_id"), "202")
        self.assertEqual(metadata.get("_accepted_selection", {}).get("targets"), {"10": "999"})
        self.assertIn(("pin_build/42", False), out["pins"])

    def test_manifest_only_verify_uses_installed_targets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "depots").mkdir()
            (root / "depots" / "42.depot").write_text("10: 100\n", encoding="utf-8")
            install = root / "steamapps" / "common" / "Test Game"
            install.mkdir(parents=True)
            _write_accela_marker(install, "42")
            bundle = root / "accela_fetch_42.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")

            host = MagicMock()
            host._active_fetches = set()
            host.main_window = MagicMock()
            game = {
                "appid": "42",
                "game_name": "Test Game",
                "install_path": str(install),
                "_is_verify": True,
                "_operation": "verify",
                "_verify_target_gids": {"10": "100"},
                "update_status": "update_available",
            }
            parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
            with patch("utils.helpers.get_base_path", return_value=root), \
                 patch("utils.paths.is_valid_download_directory", return_value=True), \
                 patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

            warning.assert_not_called()
            host.main_window.job_queue.add_job.assert_called_once()
            metadata = host.main_window.job_queue.add_job.call_args.args[1]
            self.assertEqual(metadata["selected_depots_list"], ["10"])
            self.assertEqual(metadata["manifest_overrides"], {"10": "100"})
            self.assertEqual(metadata["job_type"], "verify")
            self.assertEqual(metadata["library_path"], os.path.realpath(root))

    def test_manifest_only_verify_fails_without_installed_location(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bundle = root / "accela_fetch_42.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")

            host = MagicMock()
            host._active_fetches = set()
            host.main_window = MagicMock()
            game = {
                "appid": "42",
                "game_name": "Test Game",
                "_is_verify": True,
                "_operation": "verify",
                "_verify_target_gids": {"10": "100"},
            }
            parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "Verify Failed")
            self.assertIn("installed game location", warning.call_args.args[2])
            host._cancel_verify_fetch.assert_called_once()
            host.main_window.job_queue.add_job.assert_not_called()

    def test_verify_without_targets_fails_closed(self):
        host = MagicMock()
        host._active_fetches = set()
        host.main_window = MagicMock()
        game = {"appid": "42", "game_name": "Test Game", "_operation": "verify"}
        parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
        with tempfile.TemporaryDirectory() as temp:
            bundle = Path(temp) / "bundle.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
                LibraryActionsMixin._on_zip_parse_complete(host, parsed, str(bundle), game, None, None)

        warning.assert_called_once()
        self.assertEqual(warning.call_args.args[1], "Verify Failed")
        host._cancel_verify_fetch.assert_called_once()
        host.main_window.job_queue.add_job.assert_not_called()

    def test_pending_download_routes_only_recorded_dlc_games(self):
        for dlc in (False, True):
            with self.subTest(dlc=dlc), \
                 patch("ui.dialogs.assella_pending_dialog.AssellaPendingDialog") as cls, \
                 patch("utils.dlc_helpers.is_dlc_only_mode", return_value=dlc):
                host = MagicMock()
                dlg = cls.return_value
                dlg.removed = False
                dlg.download_requested = True
                game = {"appid": "42"}
                LibraryActionsMixin._show_pending_assella_dialog(host, game)
                (host._handle_steam_tab_game_clicked if dlc else host._fetch_game_manifest).assert_called_once_with(game)
                (host._fetch_game_manifest if dlc else host._handle_steam_tab_game_clicked).assert_not_called()

    def test_installed_dlc_click_keeps_game_details_access(self):
        host = MagicMock()
        host._refreshing = host._select_mode = host._dialog_open = False
        host._active_tab = "library"
        game = {"appid": "42"}
        item = MagicMock()
        item.data.return_value = game
        with patch("utils.dlc_helpers.is_dlc_only_mode", return_value=True), \
             patch("ui.dialogs.library.actions.QTimer.singleShot"):
            LibraryActionsMixin._on_item_selected(host, item)
        item.data.assert_called_once_with(Qt.ItemDataRole.UserRole)
        host._show_game_details_dialog.assert_called_once_with(game)
        host._handle_steam_tab_game_clicked.assert_not_called()

    def test_pinned_verify_does_not_fall_back_to_branch_bundle(self):
        host = MagicMock()
        host._active_fetches = set()
        host.settings.value.return_value = True
        with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning:
            LibraryActionsMixin._fetch_game_manifest(host, {"appid": "42"}, branch="public", is_verify=True)
        # Pinned verify routes to the pinned snapshot session (identity-
        # confirmed offline, fail-closed) — never the classic local-path
        # submit or the live branch-bundle session.
        host._start_pinned_verify_session.assert_called_once()
        host._submit_job.assert_not_called()
        host._start_verify_session.assert_not_called()
        host._handle_download_manifest.assert_not_called()

    def test_locked_target_uses_install_path_and_never_guesses(self):
        with tempfile.TemporaryDirectory() as root:
            install = Path(root) / "steamapps" / "common" / "Game"
            install.mkdir(parents=True)
            with patch("utils.paths.is_valid_download_directory", return_value=True):
                self.assertEqual(resolve_locked_target(None, "42", str(install), ["/wrong"], True), os.path.realpath(root))
            parent = MagicMock()
            parent.game_manager.get_game.return_value = {"install_path": str(install)}
            with patch("utils.paths.is_valid_download_directory", return_value=True):
                self.assertEqual(resolve_locked_target(parent, "42", None, ["/wrong"], True), os.path.realpath(root))
            self.assertIsNone(resolve_locked_target(None, "42", None, ["/wrong"], True))
            self.assertIsNone(resolve_locked_target(None, "42", str(install), [], False))

    def test_locked_target_rejects_conflicting_or_unavailable_manager_path(self):
        parent = MagicMock()
        parent.game_manager.get_game.return_value = {"library_path": "/managed"}
        with patch("utils.paths.is_valid_download_directory", return_value=True):
            self.assertIsNone(resolve_locked_target(parent, "42", "/other", [], True))
        with patch("utils.paths.is_valid_download_directory", side_effect=lambda path: path != "/managed"):
            self.assertIsNone(resolve_locked_target(parent, "42", "/other", [], True))

    def test_verify_rejects_deleted_game_dir_even_when_library_root_exists(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            deleted_game = root_path / "steamapps" / "common" / "DeletedGame"
            # Library root exists, game subfolder does NOT exist.
            host = MagicMock()
            host._active_fetches = set()
            host.game_manager = None
            game = {
                "appid": "42",
                "game_name": "DeletedGame",
                "library_path": str(root_path),
                "install_path": str(deleted_game),
                "_operation": "verify",
            }
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning, \
                 patch("utils.game_modes.resolve_installed_game_location", return_value={}):
                LibraryActionsMixin._start_verify_session(
                    host, "42", "public", "DeletedGame", game, None, str(root_path / "b.zip")
                )
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "Verify Failed")
            host._cancel_verify_fetch.assert_called_once()

            # Manifest-only verify completion must also reject when game dir is gone.
            bundle = root_path / "bundle.zip"
            with zipfile.ZipFile(bundle, "w") as z:
                z.writestr("10_100.manifest", b"manifest")
            parsed = {"appid": "42", "manifests": {"10": "100"}, "depots": {}, "buildid": "1"}
            game["_verify_target_gids"] = {"10": "100"}
            host2 = MagicMock()
            host2._active_fetches = set()
            host2.game_manager = None
            host2.main_window = MagicMock()
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning2, \
                 patch("utils.game_modes.resolve_installed_game_location", return_value={}), \
                 patch("utils.paths.is_valid_download_directory", return_value=True):
                LibraryActionsMixin._on_zip_parse_complete(
                    host2, parsed, str(bundle), game, None, None
                )
            warning2.assert_called_once()
            self.assertEqual(warning2.call_args.args[1], "Verify Failed")
            host2._cancel_verify_fetch.assert_called_once()
            host2.main_window.job_queue.add_job.assert_not_called()

    def test_resolve_installed_game_location_recovers_recent_details_path(self):
        from utils.game_modes import resolve_installed_game_location
        from ui.dialogs.game_details.info_tab import _ensure_dialog_install_path

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            game_dir = lib / "steamapps" / "common" / "Hela"
            meta_dir = game_dir / ".DepotDownloader"
            meta_dir.mkdir(parents=True)
            (meta_dir / "metadata.json").write_text(
                '{"appid": "3161310", "game_name": "Hela: of Mice & Magic"}',
                encoding="utf-8",
            )

            class _FakeDB:
                def get_standalone_games(self):
                    return {}

            # Even without appmanifest_.acf yet (ACF-Independent mode), a DB/History
            # fallback dict with install_path=None recovers the real Steam folder.
            stale_data = {
                "appid": "3161310",
                "game_name": "Hela",
                "is_installed": False,
                "installed": False,
                "install_path": None,
                "source": "history",
            }
            with patch("managers.db_manager.DatabaseManager", return_value=_FakeDB()), patch(
                "core.steam_helpers.get_steam_libraries", return_value=[str(lib)]
            ), patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                resolved = resolve_installed_game_location("3161310", stale_data)
                self.assertEqual(resolved.get("install_path"), str(game_dir))
                self.assertEqual(resolved.get("library_path"), str(lib))
                self.assertTrue(resolved.get("is_installed"))
                self.assertTrue(resolved.get("is_accela_install"))

                dialog = MagicMock()
                dialog.appid = "3161310"
                dialog.game_data = dict(stale_data)
                found_path = _ensure_dialog_install_path(dialog)
                self.assertEqual(found_path, str(game_dir))
                self.assertEqual(dialog.game_data.get("install_path"), str(game_dir))
                self.assertTrue(dialog.game_data.get("is_installed"))


    # ── install-location ownership validation ────────────────────────────────

    def test_resolver_rejects_library_root_as_install_path(self):
        from utils.game_modes import resolve_installed_game_location

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            (lib / "steamapps" / "common").mkdir(parents=True)
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                resolved = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(lib), "library_path": str(lib)}
                )
            self.assertEqual(resolved, {})

            # The game folder inside that library is still a valid install only
            # when it carries its own evidence.
            game_dir = lib / "steamapps" / "common" / "Real Game"
            game_dir.mkdir(parents=True)
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                bare = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(game_dir)}
                )
            self.assertEqual(bare, {})

            _write_accela_marker(game_dir, "42")
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                owned = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(game_dir)}
                )
            self.assertEqual(owned.get("install_path"), str(game_dir))
            self.assertTrue(owned.get("is_installed"))

    def test_resolver_rejects_folder_owned_by_another_app(self):
        from utils.game_modes import resolve_installed_game_location

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            game_dir = lib / "steamapps" / "common" / "Other Game"
            game_dir.mkdir(parents=True)
            _write_accela_marker(game_dir, "999")
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                resolved = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(game_dir)}
                )
            self.assertEqual(resolved, {})

    def test_resolver_accepts_acf_owned_game_folder(self):
        from utils.game_modes import resolve_installed_game_location

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            game_dir = lib / "steamapps" / "common" / "Acf Game"
            game_dir.mkdir(parents=True)
            (lib / "steamapps" / "appmanifest_42.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"42"\n\t"installdir"\t\t"Acf Game"\n'
                '\t"buildid"\t\t"1234"\n}\n',
                encoding="utf-8",
            )
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                resolved = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(game_dir)}
                )
            self.assertEqual(resolved.get("install_path"), str(game_dir))
            self.assertEqual(
                resolved.get("appmanifest_path"),
                str(lib / "steamapps" / "appmanifest_42.acf"),
            )
            self.assertEqual(resolved.get("library_path"), str(lib))

    def test_resolver_rejects_acf_from_a_different_appid(self):
        from utils.game_modes import resolve_installed_game_location

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            game_dir = lib / "steamapps" / "common" / "Borrowed Game"
            game_dir.mkdir(parents=True)
            (lib / "steamapps" / "appmanifest_42.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"777"\n\t"installdir"\t\t"Borrowed Game"\n}\n',
                encoding="utf-8",
            )
            with patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                resolved = resolve_installed_game_location(
                    "42", {"appid": "42", "install_path": str(game_dir)}
                )
            self.assertEqual(resolved, {})

    def test_verify_rejects_library_root_install_path(self):
        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            (lib / "steamapps" / "common").mkdir(parents=True)
            host = MagicMock()
            host._active_fetches = set()
            host.game_manager = None
            game = {
                "appid": "42",
                "game_name": "Game",
                "library_path": str(lib),
                "install_path": str(lib),
                "_operation": "verify",
            }
            with patch("ui.dialogs.library.actions.ThemedMessageBox.warning") as warning, \
                 patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                LibraryActionsMixin._start_verify_session(
                    host, "42", "public", "Game", game, None, str(lib / "b.zip")
                )
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1], "Verify Failed")
            host._cancel_verify_fetch.assert_called_once()

    def test_show_details_for_appid_hydrates_install_path(self):
        from ui.dialogs.gamelibrary import GameLibraryDialog

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            game_dir = lib / "steamapps" / "common" / "Hydrated Game"
            game_dir.mkdir(parents=True)
            _write_accela_marker(game_dir, "42")

            library = GameLibraryDialog.__new__(GameLibraryDialog)
            library._embedded_paused = False
            library.game_manager = MagicMock()
            library.game_manager.get_game.return_value = {
                "appid": "42",
                "game_name": "Hydrated Game",
                "install_path": str(game_dir),
                "library_path": str(lib),
            }
            library._show_game_details_dialog = MagicMock()
            with patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]):
                library._show_details_for_appid("42")
            shown = library._show_game_details_dialog.call_args.args[0]
            self.assertEqual(shown.get("install_path"), str(game_dir))
            self.assertTrue(shown.get("is_installed"))

    def test_show_details_for_appid_drops_stale_library_root(self):
        from ui.dialogs.gamelibrary import GameLibraryDialog

        with tempfile.TemporaryDirectory() as root:
            lib = Path(root) / "SteamLibrary"
            (lib / "steamapps" / "common").mkdir(parents=True)

            library = GameLibraryDialog.__new__(GameLibraryDialog)
            library._embedded_paused = False
            library.game_manager = MagicMock()
            library.game_manager.get_game.return_value = {
                "appid": "42",
                "game_name": "Stale Game",
                "install_path": str(lib),
                "library_path": str(lib),
            }
            library._show_game_details_dialog = MagicMock()
            with patch("core.steam_helpers.get_steam_libraries", return_value=[str(lib)]), \
                 patch("managers.db_manager.DatabaseManager") as db_cls, \
                 patch("utils.plugin_games.get_atom_game_install_info", return_value=None):
                db_cls.return_value.get_standalone_games.return_value = {}
                library._show_details_for_appid("42")
            shown = library._show_game_details_dialog.call_args.args[0]
            self.assertNotEqual(shown.get("install_path"), str(lib))
            self.assertFalse(shown.get("is_installed"))


if __name__ == "__main__":
    unittest.main()
