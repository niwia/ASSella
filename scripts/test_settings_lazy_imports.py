#!/usr/bin/env python3
"""Guard the lazy settings-tab import boundary and the probe_cdn save fix."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class SettingsLazyImportTests(unittest.TestCase):
    def run_python(self, code: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(REPO_ROOT / "src")
            env["QT_QPA_PLATFORM"] = "offscreen"
            env["XDG_CONFIG_HOME"] = tmpdir
            env["XDG_RUNTIME_DIR"] = tmpdir
            return subprocess.run(
                [sys.executable, "-c", code],
                cwd=REPO_ROOT,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )

    def assert_ok(self, result: subprocess.CompletedProcess) -> None:
        self.assertEqual(
            result.returncode,
            0,
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )

    def test_cold_settings_import_does_not_load_tab_modules(self):
        result = self.run_python(
            "import sys\n"
            "import ui.dialogs.settings\n"
            "loaded = [m for m in sys.modules if m.startswith('ui.dialogs.settings_tabs.')]\n"
            "assert not loaded, loaded\n"
        )
        self.assert_ok(result)

    def test_services_does_not_import_provider_tab(self):
        result = self.run_python(
            "import sys\n"
            "from PyQt6.QtWidgets import QApplication\n"
            "app = QApplication([])\n"
            "from ui.dialogs.settings import SettingsDialog\n"
            "dlg = SettingsDialog(initial_tab='Services')\n"
            "assert 'ui.dialogs.settings_tabs.services_tab' in sys.modules\n"
            "assert 'ui.dialogs.settings_tabs.morrenus_tab' not in sys.modules\n"
            "dlg.accept()\n"
        )
        self.assert_ok(result)

    def test_providers_does_not_import_services_tab(self):
        result = self.run_python(
            "import sys\n"
            "from PyQt6.QtWidgets import QApplication\n"
            "app = QApplication([])\n"
            "from ui.dialogs.settings import SettingsDialog\n"
            "dlg = SettingsDialog(initial_tab='Providers')\n"
            "assert 'ui.dialogs.settings_tabs.morrenus_tab' in sys.modules\n"
            "assert 'ui.dialogs.settings_tabs.services_tab' not in sys.modules\n"
            "dlg.accept()\n"
        )
        self.assert_ok(result)

    def test_unbuilt_advanced_page_does_not_reenable_probe_cdn(self):
        result = self.run_python(
            "from PyQt6.QtWidgets import QApplication\n"
            "app = QApplication([])\n"
            "from utils.settings import get_settings\n"
            "settings = get_settings()\n"
            "settings.setValue('probe_cdn', False)\n"
            "settings.sync()\n"
            "from ui.dialogs.settings import SettingsDialog\n"
            "dlg = SettingsDialog()\n"
            "assert dlg.probe_cdn_checkbox is None\n"
            "dlg.accept()\n"
            "assert settings.value('probe_cdn', True, type=bool) is False\n"
        )
        self.assert_ok(result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
