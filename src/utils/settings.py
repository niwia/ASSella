import logging
import math
from decimal import ROUND_HALF_UP, Decimal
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


# Download speed limit (omega_factor only).
#
# The persisted ``download_speed_limit_mbps`` value is a count of DECIMAL
# megabytes per second (MB/s): 1 MB/s == 1_000_000 bytes/s.  Despite the
# ``_mbps`` suffix it is *not* megabits/sec (Mbps) -- the key name follows
# the ``max_downloads``-style short naming, but the unit is bytes.  The
# value is fractional (``12.9`` means 12.9 MB/s); pre-existing integer
# values migrate losslessly (``25`` reads as 25.0).  ``0`` means
# unlimited.  Integration code must read it through
# ``get_download_speed_limit_bps`` so the conversion and bounds live in one
# place.
#
# The Settings slider is a fixed 0..1000 tick range mapped onto a much
# smaller *display range* (see below), so at a 15 MB/s range one tick is
# 0.015 MB/s (15 KB/s) instead of the coarse 1 MB/s a 0..1000 MB/s slider
# gave.  The display range never caps a download and never rewrites the
# configured limit:
#
# * Manual override -- ``download_speed_max_mbps`` (1..1000 MB/s, spinbox
#   next to the slider) sets the display range only.  Changing it does
#   not change ``download_speed_limit_mbps``.  If the manual max is below
#   the current limit, the display range expands to the current limit so
#   that limit stays reachable, rather than silently lowering it.
# * Auto -- the display range follows the observed estimate (below),
#   defaulting to 20 MB/s until a sample exists, likewise expanded to
#   include the current limit.
#
# ``download_speed_observed_max_mbps`` is a single learned scalar: the
# ceiling (integer MB/s) of the fastest sustained *uncapped* speed seen
# during ordinary downloads.  It is passive evidence about the speed
# actually delivered by the Steam CDN/proxy path -- NOT a measurement of
# line capacity, and recording it generates no speed-test traffic (no
# extra tunnels/connections).  Capped jobs must never be reported here
# (see ``record_download_speed_observation_bps``).  Only the scalar peak
# is persisted, never an array of observations.  The learned value is
# independent of the manual max: passive updates never overwrite a manual
# override, and the UI's Auto/Manual selection picks which one drives the
# display range.
DOWNLOAD_SPEED_LIMIT_SETTING_KEY = "download_speed_limit_mbps"
DOWNLOAD_SPEED_LIMIT_MAX_MBPS = 1000
DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB = 1_000_000
#: Slider ticks spanning the whole display range (0 .. ticks).
DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS = 1000
#: Display-range defaults/bounds (decimal MB/s).
DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS = 20
DOWNLOAD_SPEED_LIMIT_MIN_RANGE_MAX_MBPS = 1
DOWNLOAD_SPEED_RANGE_MODE_SETTING_KEY = "download_speed_range_mode"
DOWNLOAD_SPEED_RANGE_MODE_AUTO = "auto"
DOWNLOAD_SPEED_RANGE_MODE_MANUAL = "manual"
DOWNLOAD_SPEED_MAX_SETTING_KEY = "download_speed_max_mbps"
DOWNLOAD_SPEED_OBSERVED_SETTING_KEY = "download_speed_observed_max_mbps"
#: Largest observation worth learning from (1000 MB/s).  Faster samples
#: are rejected as implausible for this slider's domain rather than
#: clamped into a misleading 1000.
DOWNLOAD_SPEED_OBSERVATION_MAX_BPS = DOWNLOAD_SPEED_LIMIT_MAX_MBPS * DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB


def _finite_float(value: Any):
    """Return ``value`` as a finite float, or ``None`` when not usable.

    Booleans are rejected (``True`` is not a speed), as are ``None``,
    empty/non-numeric text, and the non-finite values ``nan``/``inf``/
    ``-inf`` in any form (``float("1e999")`` is ``inf`` and
    ``int(float("inf"))`` raises ``OverflowError``).
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        raw = value.strip() if isinstance(value, str) else value
        if isinstance(raw, str) and not raw:
            return None
        try:
            number = float(raw)
        except (TypeError, ValueError, OverflowError) as err:
            logger.debug("[Settings] Invalid numeric value %r: %s", value, err)
            return None
    return number if math.isfinite(number) else None


def clamp_download_speed_limit_mbps(value: Any) -> float:
    """Coerce a stored speed-limit value to a safe fractional MB/s in [0, 1000].

    Fractional values are preserved (``12.9`` stays 12.9 MB/s; old integer
    values read back as e.g. 25.0).  Invalid input (None, booleans,
    non-numeric text, NaN/inf) becomes 0.0 (unlimited); finite numeric
    input is clamped to the UI range.
    """
    number = _finite_float(value)
    if number is None:
        return 0.0
    return max(0.0, min(float(DOWNLOAD_SPEED_LIMIT_MAX_MBPS), number))


def normalize_download_speed_max_mbps(value: Any, default: int = DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS) -> int:
    """Coerce a manual slider-range max to a safe integer MB/s in [1, 1000].

    The manual max is edited with an integer spinbox.  Finite numeric
    input (including numeric text/floats) is truncated toward zero and
    clamped to [1, 1000]; anything else -- None, booleans, empty/non-numeric
    text, nan/inf -- falls back to ``default`` (itself normalized,
    ultimately 20 MB/s).
    """

    def _coerce(raw: Any):
        number = _finite_float(raw)
        return None if number is None else int(number)

    try:
        fallback = _coerce(default)
    except (TypeError, ValueError, OverflowError):
        fallback = None
    if fallback is None:
        fallback = DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS
    fallback = max(DOWNLOAD_SPEED_LIMIT_MIN_RANGE_MAX_MBPS, min(DOWNLOAD_SPEED_LIMIT_MAX_MBPS, fallback))
    result = _coerce(value)
    if result is None:
        return fallback
    return max(DOWNLOAD_SPEED_LIMIT_MIN_RANGE_MAX_MBPS, min(DOWNLOAD_SPEED_LIMIT_MAX_MBPS, result))


def normalize_download_speed_observed_max_mbps(value: Any) -> int:
    """Coerce a stored observed-speed estimate to integer MB/s in [0, 1000].

    ``0`` means "no uncapped observation recorded yet".  Invalid/non-finite
    stored values read as 0 rather than raising.
    """
    number = _finite_float(value)
    if number is None:
        return 0
    return max(0, min(DOWNLOAD_SPEED_LIMIT_MAX_MBPS, int(number)))


def normalize_max_downloads(value: Any, default: int = 8) -> int:
    """Coerce a stored concurrent-downloads count to a safe int in [1, 30].

    Shared by the Downloads/Workshop sliders and their save paths so every
    reader bounds the value identically.  Finite numeric input (including
    numeric text and floats) is truncated toward zero and clamped to
    [1, 30]; anything else -- ``None``, empty/non-numeric text, and the
    non-finite values ``nan``/``inf``/``-inf`` in any form (``int(inf)``
    raises ``OverflowError``, not ``ValueError``) -- falls back to
    ``default`` (itself normalized, ultimately 8).
    """

    def _finite_int(raw: Any):
        if isinstance(raw, bool):
            return None
        if isinstance(raw, float):
            return int(raw) if math.isfinite(raw) else None
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                return None
            try:
                return int(text)
            except ValueError:
                num = float(text)  # may raise ValueError/OverflowError
                return int(num) if math.isfinite(num) else None
        return int(raw)

    try:
        fallback = _finite_int(default)
    except (TypeError, ValueError, OverflowError):
        fallback = None
    if fallback is None:
        fallback = 8
    fallback = max(1, min(30, fallback))
    try:
        result = _finite_int(value)
    except (TypeError, ValueError, OverflowError):
        result = None
    if result is None:
        return fallback
    return max(1, min(30, result))


def _settings_or_none(settings):
    if settings is not None:
        return settings
    try:
        return get_settings()
    except Exception as err:  # pragma: no cover - defensive
        logger.debug(f"[Settings] Could not load settings: {err}")
        return None


def get_download_speed_limit_mbps(settings=None) -> float:
    """Return the configured speed limit in fractional decimal MB/s (0 = unlimited).

    Missing/invalid/non-finite stored values yield 0.0 and out-of-range
    values are clamped to [0, 1000] MB/s.
    """
    resolved = _settings_or_none(settings)
    if resolved is None:
        return 0.0
    try:
        raw = resolved.value(DOWNLOAD_SPEED_LIMIT_SETTING_KEY, 0)
    except Exception as err:
        logger.debug(f"[Settings] Invalid {DOWNLOAD_SPEED_LIMIT_SETTING_KEY}: {err}")
        return 0.0
    return clamp_download_speed_limit_mbps(raw)


def get_download_speed_limit_bps(settings=None) -> int:
    """Return the configured download speed limit in bytes/sec (0 = unlimited).

    Reads ``download_speed_limit_mbps`` (fractional decimal MB/s, *not*
    megabits/sec -- see the note above ``DOWNLOAD_SPEED_LIMIT_SETTING_KEY``)
    and converts with 1 MB == 1_000_000 bytes, rounding to the nearest
    byte/sec so values such as 12.9 MB/s or a slider tick of 0.015 MB/s
    convert exactly (12_900_000 / 15_000 bps).  Missing/invalid stored
    values yield 0 and out-of-range values are clamped to [0, 1000] MB/s,
    mirroring ``get_download_cell_id``/``get_selected_download_engine``.
    """
    return int(round(get_download_speed_limit_mbps(settings) * DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB))


def format_download_speed_limit_mbps(value: Any) -> str:
    """Display text for a fractional MB/s limit: ``"Unlimited"`` or ``"12.50 MB/s"``.

    Values are shown to two decimals so a tiny tick (e.g. 0.02 MB/s at a
    15 MB/s range) is visibly distinct from Unlimited (0).
    """
    mbps = clamp_download_speed_limit_mbps(value)
    if mbps == 0:
        return "Unlimited"
    # Half-up (not banker's) rounding, so the smallest tick at a 15 MB/s
    # range displays as 0.02 MB/s rather than the float-formatting 0.01.
    shown = Decimal(str(mbps)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{shown} MB/s"


def get_download_speed_max_mbps(settings=None) -> int:
    """Return the manual slider-range max in MB/s (1..1000, default 20).

    This is the user-entered override next to the slider.  It only sets
    the slider's display range; it never caps a download and never
    changes the configured speed limit.
    """
    resolved = _settings_or_none(settings)
    if resolved is None:
        return DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS
    try:
        raw = resolved.value(DOWNLOAD_SPEED_MAX_SETTING_KEY, DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)
    except Exception as err:
        logger.debug(f"[Settings] Invalid {DOWNLOAD_SPEED_MAX_SETTING_KEY}: {err}")
        return DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS
    return normalize_download_speed_max_mbps(raw)


def get_download_speed_range_mode(settings=None) -> str:
    """Return the slider-range mode: ``"auto"`` (default) or ``"manual"``.

    Missing/invalid stored values select Auto, whose range follows the
    observed estimate (or the 20 MB/s default until a sample exists).
    """
    resolved = _settings_or_none(settings)
    if resolved is None:
        return DOWNLOAD_SPEED_RANGE_MODE_AUTO
    try:
        raw = resolved.value(DOWNLOAD_SPEED_RANGE_MODE_SETTING_KEY, DOWNLOAD_SPEED_RANGE_MODE_AUTO)
    except Exception as err:
        logger.debug(f"[Settings] Invalid {DOWNLOAD_SPEED_RANGE_MODE_SETTING_KEY}: {err}")
        return DOWNLOAD_SPEED_RANGE_MODE_AUTO
    return (
        DOWNLOAD_SPEED_RANGE_MODE_MANUAL
        if str(raw or "").strip().lower() == DOWNLOAD_SPEED_RANGE_MODE_MANUAL
        else DOWNLOAD_SPEED_RANGE_MODE_AUTO
    )


def get_download_speed_observed_max_mbps(settings=None) -> int:
    """Return the learned observed-speed estimate in integer MB/s (0 = none yet).

    This is the ceiling of the fastest sustained uncapped speed recorded
    during ordinary downloads -- evidence about CDN/proxy delivery, not
    line capacity.
    """
    resolved = _settings_or_none(settings)
    if resolved is None:
        return 0
    try:
        raw = resolved.value(DOWNLOAD_SPEED_OBSERVED_SETTING_KEY, 0)
    except Exception as err:
        logger.debug(f"[Settings] Invalid {DOWNLOAD_SPEED_OBSERVED_SETTING_KEY}: {err}")
        return 0
    return normalize_download_speed_observed_max_mbps(raw)


def get_download_speed_auto_range_max_mbps(settings=None) -> int:
    """Return the Auto display-range base: observed estimate, else 20 MB/s."""
    observed = get_download_speed_observed_max_mbps(settings)
    if observed > 0:
        return max(DOWNLOAD_SPEED_LIMIT_MIN_RANGE_MAX_MBPS, min(DOWNLOAD_SPEED_LIMIT_MAX_MBPS, observed))
    return DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS


def get_download_speed_effective_range_max_mbps(settings=None) -> float:
    """Return the slider display-range max in MB/s for the stored state.

    The base is the manual max in Manual mode or the Auto base (observed
    estimate / 20 MB/s default) in Auto mode.  The range then expands to
    include the currently configured limit when that limit is higher, so
    the limit always stays reachable and is never silently lowered by a
    smaller range setting.  The result only sizes the slider; it does not
    cap downloads.
    """
    if get_download_speed_range_mode(settings) == DOWNLOAD_SPEED_RANGE_MODE_MANUAL:
        base = float(get_download_speed_max_mbps(settings))
    else:
        base = float(get_download_speed_auto_range_max_mbps(settings))
    return max(base, get_download_speed_limit_mbps(settings))


def record_download_speed_observation_bps(settings, speed_bps) -> bool:
    """Record one sustained uncapped speed observation; return True if accepted.

    Caller contract (enforced by the *caller*, validated again here):
    ``speed_bps`` is a sustained rate (e.g. the worker speed EMA over at
    least ~5 seconds / at least 3 wire samples, active transfer only)
    from a successful, ordinary (non-workshop) Omega download that ran
    **without** a configured speed cap.  Capped jobs must never be
    reported -- their speed measures the cap, not delivery.  This helper
    generates no traffic of its own (no speed test, no extra tunnels).

    Validation here: finite, strictly positive, and at most
    ``DOWNLOAD_SPEED_OBSERVATION_MAX_BPS`` (1000 MB/s); booleans and
    nan/inf are rejected.  An accepted observation persists only the
    learned scalar ``download_speed_observed_max_mbps`` as
    ``ceil(speed_bps / 1_000_000)`` integer MB/s, monotonically raised to
    the peak seen so far (a lower valid sample is accepted but does not
    lower the peak).  It never writes the configured limit
    (``download_speed_limit_mbps``), the manual max
    (``download_speed_max_mbps``), or the range mode, so passive learning
    can never erase a manual override or silently cap a download.
    Returns False (writing nothing) for invalid samples or unusable
    settings.
    """
    number = _finite_float(speed_bps)
    if number is None or number <= 0 or number > DOWNLOAD_SPEED_OBSERVATION_MAX_BPS:
        return False
    resolved = _settings_or_none(settings)
    if resolved is None:
        return False
    try:
        if isinstance(speed_bps, int) and not isinstance(speed_bps, bool):
            observed_mb = (int(speed_bps) + DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB - 1) // DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB
        else:
            observed_mb = int(math.ceil(number / DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB))
    except (TypeError, ValueError, OverflowError) as err:
        logger.debug(f"[Settings] Invalid download speed observation {speed_bps!r}: {err}")
        return False
    observed_mb = max(0, min(DOWNLOAD_SPEED_LIMIT_MAX_MBPS, observed_mb))
    try:
        current = normalize_download_speed_observed_max_mbps(
            resolved.value(DOWNLOAD_SPEED_OBSERVED_SETTING_KEY, 0)
        )
        if observed_mb <= current:
            return True
        resolved.setValue(DOWNLOAD_SPEED_OBSERVED_SETTING_KEY, observed_mb)
    except Exception as err:
        logger.debug(f"[Settings] Could not record download speed observation: {err}")
        return False
    try:
        sync = getattr(resolved, "sync", None)
        if callable(sync):
            sync()
    except Exception as err:  # the value is recorded; flushing is best-effort
        logger.debug(f"[Settings] Could not sync speed observation: {err}")
    return True


def clear_download_speed_observation(settings=None) -> bool:
    """Reset the learned observed estimate to 0 ("none yet"); return success.

    Only the learned scalar is cleared -- the configured limit, manual
    max and range mode are untouched.  Auto range then falls back to the
    20 MB/s default.
    """
    resolved = _settings_or_none(settings)
    if resolved is None:
        return False
    try:
        resolved.setValue(DOWNLOAD_SPEED_OBSERVED_SETTING_KEY, 0)
        sync = getattr(resolved, "sync", None)
        if callable(sync):
            sync()
    except Exception as err:
        logger.debug(f"[Settings] Could not clear download speed observation: {err}")
        return False
    return True


def download_speed_limit_mbps_to_slider_tick(mbps: Any, range_max_mbps: Any) -> int:
    """Map a fractional MB/s limit onto the fixed 0..1000 slider ticks.

    ``range_max_mbps`` is the current display range, itself normalized to
    [1, 1000] (invalid/non-finite falls back to the 20 MB/s default).
    0 MB/s maps to tick 0 (Unlimited) and the range max maps to tick 1000.
    Any *positive* value maps to at least tick 1, even one far below a
    single tick at the current range (e.g. 0.015 MB/s at a 1000 MB/s
    range): rendering it at tick 0 would falsely show Unlimited and,
    because the slider already sits at 0, the user could not clear it
    with a move to 0 (no valueChanged would ever fire).  This is a
    display mapping only -- the exact scalar stays authoritative until
    a genuine slider move chooses a tick value.
    """
    range_max = _finite_float(range_max_mbps)
    if range_max is None or range_max <= 0:
        range_max = float(DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)
    range_max = max(1.0, min(float(DOWNLOAD_SPEED_LIMIT_MAX_MBPS), range_max))
    value = clamp_download_speed_limit_mbps(mbps)
    tick = int(round(value / range_max * DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS))
    tick = max(0, min(DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS, tick))
    if value > 0 and tick == 0:
        tick = 1
    return tick


def download_speed_slider_tick_to_mbps(tick: Any, range_max_mbps: Any) -> float:
    """Map a 0..1000 slider tick back to fractional MB/s over ``range_max_mbps``.

    The result is rounded to the nearest byte/sec and back, so e.g. tick
    1 at a 15 MB/s range is exactly 0.015 MB/s (15_000 bps) and a saved
    ``12.9`` round-trips through tick 860 at a 15 MB/s range.
    """
    tick_number = _finite_float(tick)
    tick_int = 0 if tick_number is None else int(tick_number)
    tick_int = max(0, min(DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS, tick_int))
    if tick_int == 0:
        return 0.0
    range_max = _finite_float(range_max_mbps)
    if range_max is None or range_max <= 0:
        range_max = float(DOWNLOAD_SPEED_LIMIT_DEFAULT_RANGE_MBPS)
    range_max = max(1.0, min(float(DOWNLOAD_SPEED_LIMIT_MAX_MBPS), range_max))
    bps = int(round(tick_int / DOWNLOAD_SPEED_LIMIT_SLIDER_TICKS * range_max * DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB))
    return clamp_download_speed_limit_mbps(bps / DOWNLOAD_SPEED_LIMIT_BYTES_PER_MB)


def format_download_region(cell_id: Any) -> str:
    """Short display name for a download-region cell id.

    Preset cells display their short code taken from ``STEAM_DOWNLOAD_REGIONS``
    (e.g. 141 -> ``"maa2"``); cell 0 displays ``"Auto"`` and any other
    (custom) cell displays ``"cell N"``.  No codes are invented for cells
    that have no preset.  Invalid/negative input displays ``"Auto"``.
    """
    try:
        if isinstance(cell_id, str):
            text = cell_id.strip()
            try:
                cid = int(text)
            except ValueError:
                cid = int(float(text))
        else:
            cid = int(cell_id)
    except (TypeError, ValueError, OverflowError):
        return "Auto"
    if cid <= 0:
        return "Auto"
    for label, preset_id in STEAM_DOWNLOAD_REGIONS:
        if preset_id == cid:
            if "(" in label and label.rstrip().endswith(")"):
                code = label.rsplit("(", 1)[1].rstrip(")").strip().lower()
                if code:
                    return code
            return label
    return f"cell {cid}"


# Alias for callers that phrase the lookup as a getter.
get_download_region_display = format_download_region


def resolve_download_region_cell(data: Any, custom_text: Any = "") -> int:
    """Resolve a region combo selection to the cell id that will be saved.

    The single resolver shared by the Downloads-tab hint preview and the
    settings save path, so the preview can never disagree with what gets
    stored: a preset selection resolves to its cell id, while ``"custom"``
    resolves to the entered digits -- and a blank/invalid custom entry
    resolves to 0 (Auto), *not* to whatever region was previously stored.

    The resolved/saved value is authoritative for the next download job;
    already-running or resumed downloads keep the region captured when
    they started.
    """
    if data == "custom":
        text = str(custom_text or "").strip()
        if text.isdigit():
            return max(0, int(text))
        return 0
    if isinstance(data, bool):
        return 0
    if isinstance(data, int):
        return max(0, data)
    try:
        return max(0, int(str(data).strip()))
    except (TypeError, ValueError, OverflowError):
        return 0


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

