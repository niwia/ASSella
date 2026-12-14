"""Structural repair of a config.yaml that has been hand-edited badly.

Extracted from ``utils/yaml_config_manager.py``. That module is now a thin
facade that re-exports this package's public names, so every existing
``from utils.yaml_config_manager import ...`` keeps working unchanged.

Do not import across sibling modules in this package except from ``core`` -
dependencies must point in one direction (leaf -> core) to keep the package
import-cycle free.
"""

import logging

# --- imports ---------------------------------------------------------
from pathlib import Path

from utils.yaml.core import (
    _CONFIG_DISABLED,
    _atomic_write,
    _fix_additional_apps_indentation,
    _get_config_content_if_enabled,
    config_write_lock,
)
from utils.yaml.tokens import _fix_app_tokens_indentation

logger = logging.getLogger(__name__)


def fix_slssteam_config_indentation(config_path: Path) -> bool:
    """Fix indentation of AdditionalApps and AppTokens entries."""
    try:
        with config_write_lock(config_path):
            content = _get_config_content_if_enabled(config_path)
            if content is _CONFIG_DISABLED or content is None:
                return False

            fixed_content, mod_apps = _fix_additional_apps_indentation(content)
            fixed_content, mod_tokens = _fix_app_tokens_indentation(fixed_content)

            if mod_apps or mod_tokens:
                if not _atomic_write(config_path, fixed_content):
                    return False
                logger.info(f"Fixed indentation in {config_path}")
                return True

            return False

    except OSError as e:
        logger.error(f"Failed to fix indentation in {config_path}: {e}", exc_info=True)
        return False
