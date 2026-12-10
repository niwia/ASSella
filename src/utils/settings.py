import logging
import os
import threading
from pathlib import Path
from typing import Any, Tuple
from PyQt6.QtCore import QSettings

logger = logging.getLogger(__name__)

APP_NAME = "ACCELA"
ORG_NAME = "Tachibana Labs"

_settings_local = threading.local()


class RobustQSettings(QSettings):
    """Subclass of QSettings that robustly handles boolean values stored as string literals on Linux."""

    def value(self, key: str, defaultValue: Any = None, type: Any = None) -> Any:
        if type is bool or (type is None and isinstance(defaultValue, bool)):
            val = super().value(key, defaultValue)
            if val is None:
                return defaultValue
            if isinstance(val, str):
                return val.lower() in ("true", "1", "yes")
            return bool(val)

        if type is not None:
            return super().value(key, defaultValue, type)
        return super().value(key, defaultValue)


def get_settings() -> QSettings:
    """Get the application settings object.

    Returns a thread-local cached instance so that background threads each get
    their own QSettings object (QSettings is not safe to share across threads).
    This avoids creating a new object on every call while still being thread-safe.
    """
    from PyQt6 import sip

    inst = getattr(_settings_local, "instance", None)
    if inst is None or sip.isdeleted(inst):
        _settings_local.instance = RobustQSettings(ORG_NAME, APP_NAME)
        # First run preset overrides for ASSella
        if _settings_local.instance.value("assela_initialized") is None:
            _settings_local.instance.setValue("assela_initialized", True)
            _settings_local.instance.setValue("accent_color", "#a1c9fd")
            _settings_local.instance.setValue("background_color", "#111318")
            _settings_local.instance.setValue("material_preset", "ocean")
            _settings_local.instance.setValue("user_accent_color", "#a1c9fd")
            _settings_local.instance.setValue("user_background_color", "#111318")
            _settings_local.instance.setValue("workshop_steam_enabled", True)
            _settings_local.instance.setValue("workshop_max_downloads", 4)
            _settings_local.instance.setValue("use_lancache", True)
            _settings_local.instance.setValue("prompt_steam_restart", False)
            _settings_local.instance.setValue("sls_config_management", True)
            _settings_local.instance.setValue("font", "Open Sans")
            _settings_local.instance.setValue("font-size", 10)
            _settings_local.instance.setValue("font-style", "Normal")
            _settings_local.instance.sync()

        # Sanitize legacy font settings (e.g. old Accela Trixie Cyrillic typewriter font)
        try:
            saved_font = _settings_local.instance.value("font", "", type=str)
            if saved_font.lower() in ("trixiecyrg-plain", "trixiecyrg-plain regular", "trixie"):
                _settings_local.instance.setValue("font", "Open Sans")
                _settings_local.instance.sync()
            saved_font_file = _settings_local.instance.value("font-file", "", type=str)
            if "trixie" in saved_font_file.lower():
                _settings_local.instance.setValue("font-file", "")
                _settings_local.instance.sync()
        except Exception:
            pass

        # Sanitize default_download_directory (e.g. if transient /tmp was left behind)
        try:
            from utils.paths import is_blacklisted_system_path
            cur_dl = _settings_local.instance.value("default_download_directory", "", type=str)
            if cur_dl and is_blacklisted_system_path(cur_dl):
                _settings_local.instance.setValue("default_download_directory", "")
                _settings_local.instance.sync()
        except Exception:
            pass

        # Tighten permissions on the settings file. It can hold the Hubcap API
        # key and (historically) an encrypted Steam password, and QSettings
        # creates it 0644.
        try:
            path = getattr(_settings_local.instance, "fileName", lambda: "")()
            if path:
                p = Path(path)
                if p.exists() and (p.stat().st_mode & 0o077):
                    os.chmod(p, 0o600)
                    logger.info(f"Restricted settings file permissions to 0600: {p}")
        except Exception:
            pass

        # Halloween theme seasonal auto-activation (Oct 26 - Nov 5, one-time only)
        try:
            check_and_apply_halloween_theme(_settings_local.instance)
        except Exception:
            pass

        # Christmas theme seasonal auto-activation (Dec 20 - Dec 26, one-time per year)
        try:
            check_and_apply_christmas_theme(_settings_local.instance)
        except Exception as e:
            logger.debug(f"Christmas theme auto-activation skipped: {e}")

        # Migrate default download plugin to spacebunny.lua starting this version
        try:
            if not _settings_local.instance.value("spacebunny_default_migrated_v28", False, type=bool):
                cur_plugin = _settings_local.instance.value("selected_download_plugin", "")
                if not cur_plugin or cur_plugin in ("download.lua", "spacebunny1.5.lua"):
                    _settings_local.instance.setValue("selected_download_plugin", "spacebunny.lua")
                _settings_local.instance.setValue("spacebunny_default_migrated_v28", True)
                _settings_local.instance.sync()
        except Exception:
            pass

        # The content-grouped depot selector is the default now. Carry the old
        # preview toggle over so anyone who deliberately turned it off keeps
        # the classic list: the legacy key was an opt-in, the new one is an
        # opt-out, so the value inverts.
        try:
            if not _settings_local.instance.value("depot_selector_default_migrated_v33", False, type=bool):
                if _settings_local.instance.contains("use_new_depot_selector"):
                    legacy_opted_in = _settings_local.instance.value("use_new_depot_selector", False, type=bool)
                    _settings_local.instance.setValue("use_classic_depot_selector", not legacy_opted_in)
                    _settings_local.instance.remove("use_new_depot_selector")
                _settings_local.instance.setValue("depot_selector_default_migrated_v33", True)
                _settings_local.instance.sync()
        except Exception:
            pass

    return _settings_local.instance


def preserve_branch_selection(settings: Any, appid: Any) -> Tuple[str, str]:
    """Keep the branch the user already selected for a game.

    ``core.morrenus_api.get_selected_branch`` documents the invariant that a
    game installed on a beta branch must never be silently refreshed from the
    public branch, so an existing value is never overwritten. Only a game that
    never had a branch selection at all gets the "public" default.

    Returns the effective ``(selected_branch, installed_branch)`` pair for the
    caller's in-memory game data: a missing side falls back to the other one
    for display, but nothing is written except the "public" default.
    """
    appid_str = str(appid)
    selected = str(settings.value(f"selected_branch/{appid_str}", "", type=str) or "").strip()
    installed = str(settings.value(f"installed_branch/{appid_str}", "", type=str) or "").strip()
    if not selected and not installed:
        settings.setValue(f"selected_branch/{appid_str}", "public")
        settings.setValue(f"installed_branch/{appid_str}", "public")
        return "public", "public"
    return selected or installed, installed or selected


def check_and_apply_halloween_theme(settings: QSettings) -> bool:
    """Auto-activates Halloween theme once if launched between Oct 26 and Nov 5.
    
    The switch 'halloween_auto_applied' is persistently flipped to True so it never activates
    automatically again, even if the user changes or keeps the theme.
    """
    try:
        from datetime import date
        today = date.today()
        # Active window: October 26 through November 5 (inclusive)
        in_halloween_window = (today.month == 10 and today.day >= 26) or (today.month == 11 and today.day <= 5)
        if in_halloween_window:
            already_applied = settings.value("halloween_auto_applied", False, type=bool)
            if not already_applied:
                settings.setValue("halloween_auto_applied", True)
                settings.setValue("material_preset", "halloween")
                settings.setValue("accent_color", "#ffb77d")
                settings.setValue("background_color", "#141211")
                settings.setValue("user_accent_color", "#ffb77d")
                settings.setValue("user_background_color", "#141211")
                settings.sync()
                return True
    except Exception as e:
        logger.debug(f"Failed to check/apply Halloween theme: {e}")
    return False


def check_and_apply_christmas_theme(settings: QSettings) -> bool:
    """Auto-activates Christmas theme once per year if launched between Dec 15 (00:01) and Dec 27.

    The key 'christmas_auto_applied_year' stores the year it was triggered. If the user
    manually changes their theme afterwards, it never reverts back for that year.
    """
    try:
        from datetime import datetime
        now = datetime.now()
        # Active window: December 15 after 00:01 through December 27 (inclusive)
        in_christmas_window = (
            now.month == 12
            and (now.day > 15 or (now.day == 15 and (now.hour > 0 or now.minute >= 1)))
            and now.day <= 27
        )
        if in_christmas_window:
            applied_year = settings.value("christmas_auto_applied_year", 0, type=int)
            if applied_year != now.year:
                settings.setValue("christmas_auto_applied_year", now.year)
                settings.setValue("material_preset", "christmas")
                settings.setValue("accent_color", "#e63946")
                settings.setValue("background_color", "#0c1311")
                settings.setValue("user_accent_color", "#e63946")
                settings.setValue("user_background_color", "#0c1311")
                settings.sync()
                return True
    except Exception as e:
        logger.debug(f"Failed to check/apply Christmas theme: {e}")
    return False


STEAM_DOWNLOAD_REGIONS = (
    ("Auto (Geolocation)", 0),
    ("US - Chicago (ord1)", 1),
    ("US - Seattle (sea1)", 31),
    ("South America - Sao Paulo (gru1)", 25),
    ("UK - London (lhr1)", 4),
    ("Europe - Frankfurt (fra2)", 5),
    ("Europe - Warsaw (waw2)", 38),
    ("Asia - Chennai (maa2)", 141),
    ("Asia - Hong Kong (hkg1)", 34),
    ("Oceania - Sydney (syd1)", 52),
)


def get_download_cell_id(settings: QSettings) -> int:
    """Return configured Steam download region cell_id (0 = auto geolocation).

    Falls back to legacy numeric ``workshop_cell_id`` if ``download_cell_id`` has
    not been configured yet.
    """
    raw = settings.value("download_cell_id", None)
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0, int(str(raw).strip()))
        except (ValueError, TypeError) as err:
            logger.debug(f"[Settings] Invalid download_cell_id '{raw}': {err}")
    legacy = str(settings.value("workshop_cell_id", "", type=str) or "").strip()
    if legacy.isdigit():
        return max(0, int(legacy))
    return 0


def is_canary_welcome_needed() -> bool:
    """True if the Canary Welcome Slideshow should be shown (first Canary launch / onboarding)."""
    s = get_settings()
    return not s.value("canary_welcome_seen", False, type=bool)

