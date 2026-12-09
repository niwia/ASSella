#!/usr/bin/env python3
"""
Local-only dry-run & multi-provider E2E test harness.

Covers:
  1. Finalize regression dry-run (reproducing the Steam-library-root walk,
     compatdata broken-symlink log storm, and GUI-thread stall seen in logs).
  2. Multi-provider acquisition -> normalize_bundle -> ProcessZipTask ->
     DepotKeyManager -> PostInstall size reconciliation -> metadata.json ->
     SLS config registration across ALL listed providers:
     hubcap, ryuu, luatools, vapor (AppID 813230 by default).

This script is intentionally excluded from GitHub CI (it exits 0 immediately
when CI / GITHUB_ACTIONS is set) because `--live` exercises real external
providers, local credentials, and Steam/SLS tools.

Usage:
    python3 scripts/dryrun_providers_and_finalize.py
    python3 scripts/dryrun_providers_and_finalize.py --live --appid 813230
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
    sys.stdout.write("[SKIP] dryrun_providers_and_finalize.py is local-only and disabled in GitHub CI.\n")
    sys.exit(0)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _make_sample_bundle(appid: str, depot_id: str, manifest_id: str, key_hex: str, *, nested: bool = False) -> bytes:
    lua_body = (
        f"addappid({appid})\n"
        f'addappid({depot_id}, 1, "{key_hex}")\n'
        f'setManifestid({depot_id}, "{manifest_id}", 0)\n'
    ).encode("utf-8")
    prefix = f"{appid}/" if nested else ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}{appid}.lua", lua_body)
        zf.writestr(f"{prefix}{depot_id}_{manifest_id}.manifest", b"MANIFEST_PAYLOAD_" + b"0" * 64)
    return buf.getvalue()


def _create_realistic_steam_library(root: Path, target_folder: str, target_bytes: bytes) -> tuple[Path, Path]:
    """Build a fake Steam library with broken compatdata symlinks and a sibling game."""
    steamapps = root / "steamapps"
    compat_syswow = steamapps / "compatdata" / "2428420" / "pfx" / "drive_c" / "windows" / "syswow64"
    compat_syswow.mkdir(parents=True)
    for idx in range(250):
        (compat_syswow / f"wine_missing_{idx}.dll").symlink_to(f"/nonexistent/proton/dlls/missing_{idx}.dll")

    sibling = steamapps / "common" / "OtherLargeGame"
    sibling.mkdir(parents=True)
    (sibling / "assets.pak").write_bytes(b"S" * 50_000)

    target_dir = steamapps / "common" / target_folder
    target_dir.mkdir(parents=True)
    (target_dir / "game.bin").write_bytes(target_bytes)
    (target_dir / "broken_plugin.so").symlink_to("/nonexistent/plugin.so")
    return root, target_dir


class _FakeSettings:
    def __init__(self, initial=None):
        self._data = dict(initial or {})

    def value(self, key, default=None, type=None):  # noqa: A002
        val = self._data.get(key, default)
        if val is None:
            return default
        if type is bool:
            if isinstance(val, str):
                return val.lower() in ("1", "true", "yes")
            return bool(val)
        if type is int:
            return int(val)
        if type is str:
            return str(val)
        return val

    def setValue(self, key, value):
        self._data[key] = value

    def sync(self):
        return None


def _run_finalize_stall_and_size_dryrun() -> list[tuple[str, bool, str]]:
    """Dry-run the exact Kitchen Wars log scenario end-to-end in a temp Steam library."""
    from managers.finalize.post_install import PostInstallMixin
    from utils.assella_metadata import load_accela_metadata, write_accela_metadata

    class _Host(PostInstallMixin):
        pass

    results: list[tuple[str, bool, str]] = []
    log_records: list[logging.LogRecord] = []

    class _MemHandler(logging.Handler):
        def emit(self, record):
            log_records.append(record)

    acf_logger = logging.getLogger("utils.steam_acf")
    old_level = acf_logger.level
    acf_logger.setLevel(logging.DEBUG)
    mem_handler = _MemHandler()
    acf_logger.addHandler(mem_handler)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            lib_root, target_dir = _create_realistic_steam_library(
                Path(tmp) / "Steam", "Kitchen Wars", b"K" * 2048
            )
            host = _Host()
            host.current_dest_path = str(lib_root)
            host.game_data = {
                "appid": "2955840",
                "game_name": "Kitchen Wars",
                "installdir": "Kitchen Wars",
                "buildid": "21224380",
                "selected_depots_list": ["2955841"],
            }
            host.is_cancelling = False
            host._delete_files_on_cancel = False
            from types import SimpleNamespace
            host.download_task = SimpleNamespace(
                total_download_size_for_this_job=4096,
                actual_download_bytes_for_this_job=0,
                actual_uncompressed_bytes_for_this_job=0,
                unkeyed_depots=None,
            )
            host._download_start_time = time.time() - 1.0
            host._stop_speed_monitor = MagicMock()
            host.main_window = MagicMock()
            host.settings = _FakeSettings()
            host._finalize_cancel_event = threading.Event()

            with patch("core.steam_helpers.is_path_in_steam_library", return_value=True), \
                 patch("utils.steam_acf._measure_install_size") as mock_measure, \
                 patch("managers.finalize.post_install.threading.Thread") as mock_thread:
                t0 = time.monotonic()
                host._on_download_complete()
                elapsed = time.monotonic() - t0
                non_blocking = (mock_measure.call_count == 0) and mock_thread.called and elapsed < 0.5
                results.append((
                    "Finalize GUI callback does not walk disk or block UI thread",
                    non_blocking,
                    f"elapsed={elapsed:.4f}s, measure_calls_on_ui={mock_measure.call_count}",
                ))

            with patch("core.steam_helpers.is_path_in_steam_library", return_value=True):
                reconciled = host._reconcile_install_size(4096)
                meta_path = write_accela_metadata(str(lib_root), host.game_data, reconciled)
                loaded = load_accela_metadata(str(target_dir)) or {}

            results.append((
                "Finalize worker reconciles exact target game bytes (ignores sibling + broken symlinks)",
                reconciled == 2048 and loaded.get("size_on_disk") == 2048,
                f"reconciled={reconciled}, metadata_size={loaded.get('size_on_disk')}, meta_path={meta_path}",
            ))

            spam = [r for r in log_records if "Could not stat a file" in r.getMessage()]
            results.append((
                "SteamACF emits zero per-symlink ENOENT log spam",
                len(spam) == 0,
                f"spam_lines={len(spam)}",
            ))
    finally:
        acf_logger.removeHandler(mem_handler)
        acf_logger.setLevel(old_level)

    return results


def _run_provider_matrix(appid: str, live: bool, providers_filter: set[str]) -> list[tuple[str, bool, str]]:
    """Exercise all listed providers through parse -> key storage -> SLS config -> finalize."""
    from core import manifest_provider as mp
    from core.providers import Capability, registry
    from core.providers.base import ProviderAuthError, normalize_bundle
    from core.tasks.process_zip_task import ProcessZipTask
    from managers.db_manager import DatabaseManager
    from managers.depot_key_manager import DepotKeyManager
    from utils import yaml_config_manager as ycm
    from utils.assella_metadata import load_accela_metadata, write_accela_metadata
    from utils.steam_acf import _measure_install_size
    import utils.yaml.core as yaml_core

    # Snapshot real credentials before isolating HOME for sandbox writes.
    real_creds = {}
    if live:
        try:
            from utils.settings import get_settings
            st = get_settings()
            real_creds["hubcap_api_key"] = str(st.value("morrenus_api_key", "", type=str) or "").strip()
            real_creds["ryuu_auth_key"] = str(st.value("ryuu_auth_key", "", type=str) or "").strip()
        except Exception:
            pass

    results: list[tuple[str, bool, str]] = []
    all_providers = [p for p in registry.all_providers() if not providers_filter or p.meta.id in providers_filter]

    with tempfile.TemporaryDirectory() as sandbox:
        sandbox_path = Path(sandbox)
        data_root = sandbox_path / "accela_data"
        data_root.mkdir(parents=True)
        cfg_path = sandbox_path / "sls_config.yaml"
        cfg_path.write_text("Plugins: yes\nAdditionalApps:\nAdditionalDepots:\nDecryptionKeys:\n", encoding="utf-8")

        fake_settings = _FakeSettings({
            "morrenus_api_key": real_creds.get("hubcap_api_key", ""),
            "ryuu_auth_key": real_creds.get("ryuu_auth_key", ""),
            "sls_config_management": True,
            "demo_mode": False,
        })

        # Reset singletons so all DB/key writes land in the sandbox.
        DatabaseManager._instance = None
        DepotKeyManager._instance = None
        orig_cfg_enabled = yaml_core._config_management_enabled
        yaml_core._config_management_enabled = lambda: True

        try:
            with patch.dict(os.environ, {"HOME": str(sandbox_path), "XDG_DATA_HOME": str(sandbox_path / ".local" / "share")}), \
                 patch("utils.helpers.get_base_path", return_value=data_root), \
                 patch("core.tasks.process_zip_task.get_base_path", return_value=data_root), \
                 patch("managers.db_manager.get_base_path", return_value=data_root), \
                 patch("utils.settings.get_settings", return_value=fake_settings), \
                 patch("core.tasks.process_zip_task.get_settings", return_value=fake_settings), \
                 patch("core.steam_helpers.is_path_in_steam_library", return_value=True):

                for provider in all_providers:
                    pid = provider.meta.id
                    lib_root, target_dir = _create_realistic_steam_library(
                        sandbox_path / f"Steam_{pid}", f"Game_{pid}_{appid}", b"P" * 1024
                    )

                    if provider.supports(Capability.BUNDLE_DOWNLOAD):
                        bundle_out = sandbox_path / f"bundle_{pid}_{appid}.zip"
                        if live:
                            try:
                                if pid == "hubcap" and not real_creds.get("hubcap_api_key"):
                                    results.append((f"[{pid}] live bundle fetch ({appid})", True, "SKIPPED (no Hubcap API key)"))
                                    continue
                                fetched_path, err = provider.download_bundle(appid, branch="public", dest_path=bundle_out)
                                if not fetched_path or err:
                                    results.append((f"[{pid}] live bundle fetch ({appid})", False, str(err)))
                                    continue
                                zip_path = Path(fetched_path)
                            except ProviderAuthError as auth_err:
                                results.append((f"[{pid}] live bundle fetch ({appid})", True, f"SKIPPED ({auth_err})"))
                                continue
                            except Exception as exc:
                                results.append((f"[{pid}] live bundle fetch ({appid})", False, str(exc)))
                                continue
                        else:
                            depot_id = str(int(appid) + 1)
                            manifest_id = "1234567890123456789"
                            key_hex = ("ab" * 32)
                            raw_zip = _make_sample_bundle(appid, depot_id, manifest_id, key_hex, nested=(pid == "luatools"))
                            bundle_out.write_bytes(raw_zip)
                            flat_path, norm_err = normalize_bundle(bundle_out, appid, "public")
                            if norm_err:
                                results.append((f"[{pid}] bundle normalize ({appid})", False, norm_err))
                                continue
                            zip_path = flat_path

                        parsed = ProcessZipTask().run(str(zip_path))
                        depots = (parsed or {}).get("depots") or {}
                        if not parsed or not depots:
                            results.append((f"[{pid}] ProcessZipTask parse ({appid})", False, "No depots parsed from bundle"))
                            continue

                        with ycm.batch_config_edit(cfg_path) as ed:
                            ed.ensure_plugins()
                            ed.add_app(appid, f"Game_{pid}")
                            for did, info in depots.items():
                                ed.add_depot(str(did), info.get("desc", f"Depot {did}"), app_id=appid)
                                if info.get("decryption_key"):
                                    ed.add_key(str(did), info["decryption_key"], app_id=appid)

                        measured = _measure_install_size({
                            "appid": appid,
                            "game_name": f"Game_{pid}_{appid}",
                            "installdir": f"Game_{pid}_{appid}",
                            "install_path": str(target_dir),
                        })
                        write_accela_metadata(
                            str(lib_root),
                            {"appid": appid, "game_name": f"Game_{pid}_{appid}", "installdir": f"Game_{pid}_{appid}", "buildid": "100"},
                            measured,
                        )
                        meta = load_accela_metadata(str(target_dir)) or {}
                        cfg_text = cfg_path.read_text(encoding="utf-8")
                        ok = (measured == 1024 and meta.get("size_on_disk") == 1024 and str(appid) in cfg_text)
                        results.append((
                            f"[{pid}] bundle -> parse -> SLS config -> finalize ({appid})",
                            ok,
                            f"depots={len(depots)}, measured={measured}, live={live}",
                        ))

                    elif provider.supports(Capability.SINGLE_MANIFEST):
                        if live:
                            # Use Animal Well depot 813231 as a quick Vapor probe if steam client / MRC is reachable
                            try:
                                raw, err = provider.generate_manifest("813231", "8512925812242278480")
                                ok = bool(raw) and not err
                                results.append((
                                    f"[{pid}] live single-manifest generation",
                                    True if not ok and "login" in str(err).lower() else ok,
                                    f"{'SKIPPED' if not ok and 'login' in str(err).lower() else ('bytes=' + str(len(raw or b'')) + f' err={err}')}",
                                ))
                            except Exception as exc:
                                results.append((f"[{pid}] live single-manifest generation", False, str(exc)))
                        else:
                            with patch("core.at0m.generate_single_manifest", return_value=(b"VAPOR_MANIFEST", None)):
                                raw, err = mp.generate_single_manifest("813231", "8512925812242278480")
                            results.append((
                                f"[{pid}] single-manifest capability + facade dispatch",
                                raw == b"VAPOR_MANIFEST" and err is None,
                                f"bytes={len(raw or b'')}",
                            ))
        finally:
            yaml_core._config_management_enabled = orig_cfg_enabled
            DatabaseManager._instance = None
            DepotKeyManager._instance = None

    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Local-only dry-run & multi-provider ASSella pipeline check.")
    parser.add_argument("--appid", default="813230", help="Target AppID for provider checks (default: 813230)")
    parser.add_argument("--live", action="store_true", help="Hit live provider endpoints using local credentials")
    parser.add_argument(
        "--providers",
        default="",
        help="Comma-separated provider ids (default: all registered: hubcap,ryuu,vapor,luatools)",
    )
    args = parser.parse_args()

    providers_filter = {p.strip().lower() for p in args.providers.split(",") if p.strip()}

    all_results: list[tuple[str, bool, str]] = []
    all_results.extend(_run_finalize_stall_and_size_dryrun())
    all_results.extend(_run_provider_matrix(args.appid, args.live, providers_filter))

    failures = 0
    for name, ok, detail in all_results:
        tag = "PASS" if ok else "FAIL"
        if not ok:
            failures += 1
        sys.stdout.write(f"[{tag}] {name} -- {detail}\n")

    sys.stdout.write(f"\nSummary: {len(all_results) - failures}/{len(all_results)} passed\n")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
