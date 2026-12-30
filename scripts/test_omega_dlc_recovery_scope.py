#!/usr/bin/env python3
"""Omega-recovery DLC-only scope contract tests for ``dlc_helpers``.

Guards the remaining reviewer HIGH: a resumed DLC-only job must apply
the *persisted* intent scope (``selected_dlcs`` AppIDs +
``desired_depot_ids``) directly, never re-derive it from current
settings, saved depot selections, or network discovery; the parent
AppID must never land in ``AdditionalApps``; an explicit empty scope
is meaningful (distinct from unknown); already-correct config is a
success while a failed batch write is a failure.

Hermetic: isolated temp HOME/XDG, config-management gate enabled on
the temp config, current-settings probes and every network entry
point patched to raise. No live Steam/Hubcap, no real user config.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PARENT = "480"
DLC_SELECTED = "1001"
DLC_STALE = "1002"
DEPOT_BASE = "4810"
DEPOT_SELECTED = "4811"
DEPOT_STALE = "4812"
KEY_SELECTED = "a" * 64
KEY_STALE = "b" * 64

SEED_CONFIG = f"""Plugins: yes
AdditionalApps:
  - {PARENT} # Fake Game
  - {DLC_STALE} # [DLC] Stale DLC / Fake Game
  - 999999 # Foreign Game
AdditionalDepots:
  - {DEPOT_BASE} # Base Depot ({PARENT})
  - {DEPOT_STALE} # Stale DLC ({PARENT})
  - {DEPOT_SELECTED} # Selected DLC ({PARENT})
  - 9991 # Foreign Depot (999999)
DecryptionKeys:
  {PARENT}: {"c" * 64} # AppKey ({PARENT})
  {DEPOT_STALE}: {KEY_STALE} # Stale DLC ({PARENT})
  9991: {"d" * 64} # Foreign (999999)
ManifestIds:
  {DEPOT_STALE}: 555
  {DEPOT_SELECTED}: 556
FakeAppIds:
  {PARENT}: 12345
LaunchOptions:
  {PARENT}: LD_AUDIT=/opt/netsock.so %command%
"""


def _game_data(selected, desired, with_intent=True):
    intent = {}
    if with_intent:
        intent = {
            "is_dlc_only": True,
            "selected_dlcs": list(selected),
            "desired_depot_ids": list(desired),
        }
    gd = {
        "appid": PARENT,
        "game_name": "Fake Game",
        "from_omega_resume": True,
        "install_path": "/nonexistent/fake-game",
        "dlcs": {DLC_SELECTED: "Selected DLC", DLC_STALE: "Stale DLC"},
        "depots": {
            DEPOT_BASE: {"desc": "Base Depot"},
            DEPOT_SELECTED: {
                "desc": "Selected DLC",
                "dlcappid": DLC_SELECTED,
                "key": KEY_SELECTED,
            },
            DEPOT_STALE: {
                "desc": "Stale DLC",
                "dlcappid": DLC_STALE,
                "key": KEY_STALE,
            },
        },
        "depot_keys": {DEPOT_SELECTED: KEY_SELECTED},
    }
    if with_intent:
        gd["_omega_install_intent"] = intent
        # Mirrors omega_resume's reconstruction into game_data.
        gd["selected_dlcs"] = list(selected)
        gd["selected_dlc_appids"] = list(selected)
    return gd


class TestOmegaDlcRecoveryScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PyQt6.QtWidgets import QApplication

            cls._app = QApplication.instance() or QApplication([])
        except Exception:
            cls._app = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="omega-dlc-scope-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        (self.home / ".config").mkdir(parents=True)
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_DATA_HOME": str(self.home / ".local" / "share"),
                "XDG_RUNTIME_DIR": str(self.home / ".runtime"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

        import utils.dlc_helpers as dlc_helpers
        import utils.yaml.core as yaml_core

        self.dlc_helpers = dlc_helpers
        self.config = Path(self.tmp.name) / "config.yaml"
        self.config.write_text(SEED_CONFIG, encoding="utf-8")
        self.inode = self.config.stat().st_ino

        # Config management enabled for the temp config (clean-runner gate).
        p = patch.object(yaml_core, "_config_management_enabled", lambda: True)
        p.start()
        self.addCleanup(p.stop)

        # Current settings / saved selections must NOT be consulted in
        # recovery, and no network discovery may run: all raise if hit.
        for target, name in (
            (dlc_helpers, "is_dlc_only_mode"),
            (dlc_helpers, "get_saved_depot_selection"),
            (dlc_helpers, "get_all_dlcs_for_app"),
        ):
            p = patch.object(
                target,
                name,
                side_effect=AssertionError(f"{name} consulted during recovery"),
            )
            p.start()
            self.addCleanup(p.stop)
        p = patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("network consulted during recovery"),
        )
        p.start()
        self.addCleanup(p.stop)
        # Depotcache manifest mirroring is an unrelated side effect.
        p = patch(
            "core.native_steam.native_steam_handoff.sync_manifests_to_depotcache",
            return_value=None,
        )
        p.start()
        self.addCleanup(p.stop)

    def _apps(self):
        from utils.yaml_config_manager import get_additional_apps

        return set(get_additional_apps(self.config))

    def _depots(self):
        from utils.yaml_config_manager import get_additional_depots

        return set(get_additional_depots(self.config))

    def _keys(self):
        from utils.yaml_config_manager import get_decryption_keys

        return get_decryption_keys(self.config)

    def test_persisted_scope_applied_twice_parent_excluded(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        gd = _game_data([DLC_SELECTED], [DEPOT_SELECTED])
        for _ in range(2):
            # No explicit kwargs: scope comes from the persisted intent
            # in game_data, passed directly through sync -> purge.
            self.assertTrue(
                sync_dlc_only_sls_config(
                    self.config, PARENT, "Fake Game", gd, allow_network=False
                ),
                "exact-scope sync must succeed, including already-correct",
            )
            self.assertEqual(self._apps(), {DLC_SELECTED, "999999"})
            self.assertNotIn(PARENT, self._apps())
            self.assertEqual(self._depots(), {DEPOT_SELECTED, "9991"})
            keys = self._keys()
            self.assertEqual(keys.get(DEPOT_SELECTED), KEY_SELECTED)
            self.assertNotIn(DEPOT_STALE, keys)
            self.assertNotIn(PARENT, keys)
            self.assertEqual(keys.get("9991"), "d" * 64)
            self.assertEqual(oct(self.config.stat().st_mode)[-3:], "600")
        text = self.config.read_text(encoding="utf-8")
        self.assertNotIn("FakeAppIds:\n  480:", text)
        self.assertNotIn("netsock.so", text)
        from core.native_steam.steam_manifest_pinning import get_manifest_ids

        self.assertEqual(get_manifest_ids(self.config), {DEPOT_SELECTED: "556"})

    def test_explicit_empty_scope_applied_twice(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        gd = _game_data([], [])
        for _ in range(2):
            self.assertTrue(
                sync_dlc_only_sls_config(
                    self.config, PARENT, "Fake Game", gd, allow_network=False
                )
            )
            self.assertEqual(self._apps(), {"999999"})
            self.assertEqual(self._depots(), {"9991"})
            self.assertNotIn(PARENT, self._keys())
            self.assertNotIn(DEPOT_STALE, self._keys())
            self.assertEqual(oct(self.config.stat().st_mode)[-3:], "600")

    def test_direct_kwargs_override_and_purge_contract(self):
        from utils.dlc_helpers import (
            purge_and_sanitize_for_dlc_only,
            sync_dlc_only_sls_config,
        )

        # Caller (post_install) passes the persisted scope directly.
        gd = _game_data([DLC_SELECTED], [DEPOT_SELECTED], with_intent=False)
        self.assertTrue(
            sync_dlc_only_sls_config(
                self.config,
                PARENT,
                "Fake Game",
                gd,
                allow_network=False,
                selected_dlcs=[DLC_SELECTED],
                desired_depot_ids=[DEPOT_SELECTED],
                is_dlc_only=True,
            )
        )
        self.assertEqual(self._apps(), {DLC_SELECTED, "999999"})

        # Direct purge with an explicit empty scope, second run also ok.
        for _ in range(2):
            res = purge_and_sanitize_for_dlc_only(
                PARENT,
                "Fake Game",
                game_data=gd,
                config_path=self.config,
                selected_dlcs=[],
                desired_depot_ids=[],
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["config_ok"], res)
            self.assertFalse(res["refused"], res)
        self.assertEqual(self._apps(), {"999999"})
        self.assertNotIn(PARENT, self._apps())

    def test_legacy_recovery_without_exact_scope_refused(self):
        from utils.dlc_helpers import (
            purge_and_sanitize_for_dlc_only,
            sync_dlc_only_sls_config,
        )

        before = self.config.read_bytes()
        legacy = _game_data([], [], with_intent=False)
        # No intent, no selected keys, no explicit kwargs: refuse.
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", legacy, allow_network=False
            )
        )
        self.assertEqual(self.config.read_bytes(), before)

        res = purge_and_sanitize_for_dlc_only(
            PARENT, "Fake Game", game_data=legacy, config_path=self.config
        )
        self.assertTrue(res["refused"], res)
        self.assertFalse(res["ok"], res)
        self.assertIn("persisted", res["error"])
        self.assertEqual(self.config.read_bytes(), before)

        # Partial scope (intent missing desired_depot_ids) also refuses.
        partial = _game_data([DLC_SELECTED], [DEPOT_SELECTED])
        del partial["_omega_install_intent"]["desired_depot_ids"]
        del partial["selected_dlcs"]
        del partial["selected_dlc_appids"]
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", partial, allow_network=False
            )
        )
        self.assertEqual(self.config.read_bytes(), before)

    def test_real_writer_failure_is_false_and_leaves_file(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        gd = _game_data([DLC_SELECTED], [DEPOT_SELECTED])
        before = self.config.read_bytes()
        with patch("utils.yaml.core._atomic_write", return_value=False):
            result = sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        self.assertFalse(result)
        self.assertEqual(self.config.read_bytes(), before)

    def test_ordinary_non_recovery_dlc_only_still_works(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        gd = _game_data([DLC_SELECTED], [DEPOT_SELECTED], with_intent=False)
        del gd["from_omega_resume"]
        gd.pop("selected_dlcs", None)
        gd.pop("selected_dlc_appids", None)
        # Legacy dialog selection (mixed depot ids) drives the mapping.
        gd["selected_depots"] = [DEPOT_SELECTED]
        with patch.object(
            self.dlc_helpers, "is_dlc_only_mode", return_value=True
        ), patch.object(
            self.dlc_helpers, "get_saved_depot_selection", return_value=[]
        ):
            self.assertTrue(
                sync_dlc_only_sls_config(
                    self.config, PARENT, "Fake Game", gd, allow_network=False
                )
            )
        self.assertEqual(self._apps(), {DLC_SELECTED, "999999"})
        self.assertNotIn(PARENT, self._apps())

SPARSE_CONFIG = f"""Plugins: yes
AdditionalApps:
  - {PARENT} # Fake Game
  - {DLC_STALE} # [DLC] Stale DLC / Fake Game
  - 999999 # Foreign Game
AdditionalDepots:
DecryptionKeys:
FakeAppIds:
LaunchOptions:
ManifestIds:
"""


class TestOmegaDlcSparsePayload(unittest.TestCase):
    """Sparse production resume payload: empty ``depots``, no ``dlcs``
    map, stale DLC only as a tagged AdditionalApps entry, decryption
    key only in ``_resume_keys`` (actual resume payload provenance)."""

    @classmethod
    def setUpClass(cls):
        try:
            from PyQt6.QtWidgets import QApplication

            cls._app = QApplication.instance() or QApplication([])
        except Exception:
            cls._app = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="omega-dlc-sparse-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        (self.home / ".config").mkdir(parents=True)
        self.game_dir = Path(self.tmp.name) / "game"
        self.game_dir.mkdir(parents=True)
        env = patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "XDG_DATA_HOME": str(self.home / ".local" / "share"),
                "XDG_RUNTIME_DIR": str(self.home / ".runtime"),
            },
        )
        env.start()
        self.addCleanup(env.stop)

        import utils.dlc_helpers as dlc_helpers
        import utils.yaml.core as yaml_core

        self.dlc_helpers = dlc_helpers
        self.config = Path(self.tmp.name) / "config.yaml"
        self.config.write_text(SPARSE_CONFIG, encoding="utf-8")

        p = patch.object(yaml_core, "_config_management_enabled", lambda: True)
        p.start()
        self.addCleanup(p.stop)
        for target, name in (
            (dlc_helpers, "is_dlc_only_mode"),
            (dlc_helpers, "get_saved_depot_selection"),
            (dlc_helpers, "get_all_dlcs_for_app"),
        ):
            p = patch.object(
                target,
                name,
                side_effect=AssertionError(f"{name} consulted during recovery"),
            )
            p.start()
            self.addCleanup(p.stop)
        p = patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("network consulted during recovery"),
        )
        p.start()
        self.addCleanup(p.stop)
        p = patch(
            "core.native_steam.native_steam_handoff.sync_manifests_to_depotcache",
            return_value=None,
        )
        p.start()
        self.addCleanup(p.stop)

    def _sparse_gd(self, selected, desired, resume_keys):
        return {
            "appid": PARENT,
            "game_name": "Fake Game",
            "from_omega_resume": True,
            "install_path": str(self.game_dir),
            "_omega_install_intent": {
                "is_dlc_only": True,
                "selected_dlcs": list(selected),
                "desired_depot_ids": list(desired),
            },
            "selected_dlcs": list(selected),
            "selected_dlc_appids": list(selected),
            "depots": {},
            "_resume_keys": dict(resume_keys),
        }

    def _write_wrapper_ownership(self, owned):
        import json

        meta_dir = self.game_dir / ".DepotDownloader"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "accela_wrapper_metadata.json").write_text(
            json.dumps({"selected_dlcs": list(owned)}), encoding="utf-8"
        )

    def _apps(self):
        from utils.yaml_config_manager import get_additional_apps

        return set(get_additional_apps(self.config))

    def _depots(self):
        from utils.yaml_config_manager import get_additional_depots

        return set(get_additional_depots(self.config))

    def _keys(self):
        from utils.yaml_config_manager import get_decryption_keys

        return get_decryption_keys(self.config)

    def test_sparse_unattributed_stale_refused_and_preserved(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        gd = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: KEY_SELECTED})
        before = self.config.read_bytes()
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        )
        # Preserved, not pruned by guessing, and not claimed as success.
        self.assertEqual(self.config.read_bytes(), before)
        self.assertIn(DLC_STALE, self._apps())

    def test_sparse_trusted_ownership_and_resume_key_applied_twice(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        self._write_wrapper_ownership([DLC_STALE])
        gd = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: KEY_SELECTED})
        for _ in range(2):
            self.assertTrue(
                sync_dlc_only_sls_config(
                    self.config, PARENT, "Fake Game", gd, allow_network=False
                )
            )
            self.assertEqual(self._apps(), {DLC_SELECTED, "999999"})
            self.assertEqual(self._depots(), {DEPOT_SELECTED})
            self.assertEqual(self._keys().get(DEPOT_SELECTED), KEY_SELECTED)

    def test_sparse_missing_or_mismatched_required_key_refused(self):
        import hashlib

        from utils.dlc_helpers import (
            purge_and_sanitize_for_dlc_only,
            sync_dlc_only_sls_config,
        )

        self._write_wrapper_ownership([DLC_STALE])
        before = self.config.read_bytes()

        # Key absent from every trusted source.
        gd = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        res = purge_and_sanitize_for_dlc_only(
            PARENT,
            "Fake Game",
            install_path=str(self.game_dir),
            game_data=gd,
            config_path=self.config,
            selected_dlcs=[DLC_SELECTED],
            desired_depot_ids=[DEPOT_SELECTED],
        )
        self.assertTrue(res["refused"], res)
        self.assertEqual(res["missing_keys"], [DEPOT_SELECTED], res)
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        )
        self.assertEqual(self.config.read_bytes(), before)

        # Key present but fingerprint-mismatched: rejected, still missing.
        gd2 = self._sparse_gd(
            [DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: KEY_SELECTED}
        )
        gd2["_resume_key_fingerprints"] = {
            DEPOT_SELECTED: hashlib.sha1(("f" * 64).encode("utf-8")).hexdigest()
        }
        res2 = purge_and_sanitize_for_dlc_only(
            PARENT,
            "Fake Game",
            install_path=str(self.game_dir),
            game_data=gd2,
            config_path=self.config,
            selected_dlcs=[DLC_SELECTED],
            desired_depot_ids=[DEPOT_SELECTED],
        )
        self.assertTrue(res2["refused"], res2)
        self.assertEqual(res2["keys_from_resume"], [], res2)
        self.assertEqual(self.config.read_bytes(), before)

        # Invalid (non-64-hex) resume key material: rejected.
        gd3 = self._sparse_gd(
            [DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: "not-a-key"}
        )
        res3 = purge_and_sanitize_for_dlc_only(
            PARENT,
            "Fake Game",
            install_path=str(self.game_dir),
            game_data=gd3,
            config_path=self.config,
            selected_dlcs=[DLC_SELECTED],
            desired_depot_ids=[DEPOT_SELECTED],
        )
        self.assertTrue(res3["refused"], res3)
        self.assertEqual(self.config.read_bytes(), before)

    @staticmethod
    def _fp(key_text):
        import hashlib

        return hashlib.sha1(key_text.encode("utf-8")).hexdigest()

    def _seed_config_key(self, key_text):
        self.config.write_text(
            SPARSE_CONFIG.replace(
                "DecryptionKeys:\n",
                f"DecryptionKeys:\n  {DEPOT_SELECTED}: {key_text} # Selected DLC ({PARENT})\n",
            ),
            encoding="utf-8",
        )

    def test_sparse_wrong_config_key_with_fingerprint_refused(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        wrong = "e" * 64
        self._seed_config_key(wrong)
        self._write_wrapper_ownership([DLC_STALE])
        gd = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        gd["_resume_key_fingerprints"] = {DEPOT_SELECTED: self._fp(KEY_SELECTED)}
        before = self.config.read_bytes()
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        )
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self._keys().get(DEPOT_SELECTED), wrong)

    def test_sparse_wrong_metadata_and_depot_keys_refused(self):
        from utils.dlc_helpers import (
            purge_and_sanitize_for_dlc_only,
            sync_dlc_only_sls_config,
        )

        wrong = "e" * 64
        self._write_wrapper_ownership([DLC_STALE])
        before = self.config.read_bytes()

        gd_meta = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        gd_meta["depots"] = {
            DEPOT_SELECTED: {"desc": "Selected DLC", "dlcappid": DLC_SELECTED, "key": wrong}
        }
        gd_meta["_resume_key_fingerprints"] = {DEPOT_SELECTED: self._fp(KEY_SELECTED)}
        res = purge_and_sanitize_for_dlc_only(
            PARENT,
            "Fake Game",
            install_path=str(self.game_dir),
            game_data=gd_meta,
            config_path=self.config,
            selected_dlcs=[DLC_SELECTED],
            desired_depot_ids=[DEPOT_SELECTED],
        )
        self.assertTrue(res["refused"], res)
        self.assertEqual(res["missing_keys"], [DEPOT_SELECTED], res)
        self.assertEqual(self.config.read_bytes(), before)

        gd_dk = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        gd_dk["depot_keys"] = {DEPOT_SELECTED: wrong}
        gd_dk["_resume_key_fingerprints"] = {DEPOT_SELECTED: self._fp(KEY_SELECTED)}
        self.assertFalse(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd_dk, allow_network=False
            )
        )
        self.assertEqual(self.config.read_bytes(), before)

    def test_sparse_valid_resume_overrides_wrong_config_and_metadata(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        wrong = "e" * 64
        self._seed_config_key(wrong)
        self._write_wrapper_ownership([DLC_STALE])
        gd = self._sparse_gd(
            [DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: KEY_SELECTED}
        )
        gd["depots"] = {
            DEPOT_SELECTED: {"desc": "Selected DLC", "dlcappid": DLC_SELECTED, "key": wrong}
        }
        gd["_resume_key_fingerprints"] = {DEPOT_SELECTED: self._fp(KEY_SELECTED)}
        self.assertTrue(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        )
        # Actual writer outcome: the wrong config key was replaced.
        self.assertEqual(self._keys().get(DEPOT_SELECTED), KEY_SELECTED)
        self.assertEqual(self._apps(), {DLC_SELECTED, "999999"})
        self.assertEqual(self._depots(), {DEPOT_SELECTED})

        # Wrong resume candidate falls through to a matching source.
        self._seed_config_key("f" * 64)
        gd2 = self._sparse_gd(
            [DLC_SELECTED], [DEPOT_SELECTED], {DEPOT_SELECTED: wrong}
        )
        gd2["depots"] = {
            DEPOT_SELECTED: {"desc": "Selected DLC", "dlcappid": DLC_SELECTED, "key": KEY_SELECTED}
        }
        gd2["_resume_key_fingerprints"] = {DEPOT_SELECTED: self._fp(KEY_SELECTED)}
        self.assertTrue(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd2, allow_network=False
            )
        )
        self.assertEqual(self._keys().get(DEPOT_SELECTED), KEY_SELECTED)

    def test_sparse_fingerprint_absent_deliberate_valid64_accepted(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        # Deliberate semantics (mirroring omega_resume.inspect and the
        # finalizer): with NO saved fingerprint for the depot, any
        # valid 64-hex candidate is accepted from any source.
        accepted = "e" * 64
        self._seed_config_key(accepted)
        self._write_wrapper_ownership([DLC_STALE])
        gd = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        self.assertNotIn("_resume_key_fingerprints", gd)
        self.assertTrue(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd, allow_network=False
            )
        )
        self.assertEqual(self._keys().get(DEPOT_SELECTED), accepted)

        # Same absent-fingerprint semantics for depot metadata.
        self.config.write_text(SPARSE_CONFIG, encoding="utf-8")
        gd2 = self._sparse_gd([DLC_SELECTED], [DEPOT_SELECTED], {})
        gd2["depots"] = {
            DEPOT_SELECTED: {"desc": "Selected DLC", "dlcappid": DLC_SELECTED, "key": accepted}
        }
        self.assertTrue(
            sync_dlc_only_sls_config(
                self.config, PARENT, "Fake Game", gd2, allow_network=False
            )
        )
        self.assertEqual(self._keys().get(DEPOT_SELECTED), accepted)

    def test_sparse_explicit_empty_with_trusted_ownership(self):
        from utils.dlc_helpers import sync_dlc_only_sls_config

        self._write_wrapper_ownership([DLC_STALE])
        gd = self._sparse_gd([], [], {})
        for _ in range(2):
            self.assertTrue(
                sync_dlc_only_sls_config(
                    self.config, PARENT, "Fake Game", gd, allow_network=False
                )
            )
            self.assertEqual(self._apps(), {"999999"})
            self.assertEqual(self._depots(), set())
            self.assertEqual(self._keys(), {})

    def test_rescope_preserves_shared_manifest_pin_for_other_game(self):
        """Standards S3: DLC re-scoping removes unselected unshared ManifestIds
        but preserves ManifestIds shared with another game."""
        from utils.dlc_helpers import purge_and_sanitize_for_dlc_only
        from core.native_steam.steam_manifest_pinning import get_manifest_ids

        self.config.write_text(
            "Plugins: yes\n"
            f"AdditionalApps:\n  - {DLC_SELECTED}\n  - {DLC_STALE}\n"
            f"AdditionalDepots:\n  - {DEPOT_SELECTED}\n  - {DEPOT_STALE}\n"
            f"DecryptionKeys:\n  {DEPOT_SELECTED}: {KEY_SELECTED}\n  {DEPOT_STALE}: {KEY_STALE}\n"
            f"ManifestIds:\n  {DEPOT_SELECTED}: 1111111\n  {DEPOT_STALE}: 2222222\n",
            encoding="utf-8",
        )
        gd = _game_data([DLC_SELECTED], [DEPOT_SELECTED])
        with patch(
            "utils.yaml_config_manager.is_depot_shared_with_other_games",
            side_effect=lambda did, **_k: str(did) == DEPOT_STALE,
        ):
            summary = purge_and_sanitize_for_dlc_only(
                PARENT,
                "Fake Game",
                game_data=gd,
                config_path=self.config,
                selected_dlcs=[DLC_SELECTED],
                desired_depot_ids=[DEPOT_SELECTED],
            )
        self.assertTrue(summary["config_ok"])
        pins = get_manifest_ids(self.config)
        self.assertIn(DEPOT_STALE, pins, "shared depot manifest pin must be preserved")
        self.assertEqual(pins[DEPOT_STALE], "2222222")
        self.assertIn(DEPOT_SELECTED, pins)


if __name__ == "__main__":
    unittest.main(verbosity=2)
