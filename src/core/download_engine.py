"""
Modular download-engine selection for ASSella.

Supports swapping between the native Rust ``omega_factor`` engine (default when
a binary is available) and the legacy ``.NET`` ``DepotDownloaderMod`` engine
via Settings -> Advanced -> Download Engine.

This module intentionally avoids importing PyQt6 at import time so Qt-free
helpers such as ``manifest_dump`` can inspect engine selection without loading
GUI modules.
"""

import logging
import os
import platform
import shutil
from typing import Optional

logger = logging.getLogger(__name__)

ENGINE_OMEGA = "omega_factor"
ENGINE_DDM = "depotdownloader"
DEFAULT_DOWNLOAD_ENGINE = ENGINE_OMEGA

DOWNLOAD_ENGINE_OPTIONS = (
    ("omega_factor (Default — Native Rust)", ENGINE_OMEGA),
    ("DepotDownloaderMod (Legacy .NET)", ENGINE_DDM),
)


# ELF e_machine values for the hosts we ship omega_factor builds for.
_ELF_MACHINE_BY_HOST = {"x86_64": 62, "amd64": 62, "aarch64": 183, "arm64": 183}


def _candidate_arch_ok(path) -> bool:
    """True unless `path` is an ELF binary built for a different host arch.

    The x86_64 source tarball ships `deps/omega_factor` (x86_64 ELF); on an
    aarch64 install the bare-name fallback would otherwise select it and die
    with `Exec format error` instead of falling back to DepotDownloaderMod.
    Non-ELF candidates (scripts/wrappers) and unreadable files are accepted
    and left for the OS loader to judge.
    """
    expected = _ELF_MACHINE_BY_HOST.get((platform.machine() or "").lower())
    if expected is None:
        return True
    try:
        with open(path, "rb") as fh:
            header = fh.read(20)
    except OSError:
        return True
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return True
    byte_order = "little" if header[5] == 1 else "big"
    e_machine = int.from_bytes(header[18:20], byte_order)
    if e_machine == expected:
        return True
    logger.warning(
        "[DownloadEngine] Skipping omega_factor at %s: ELF machine %s does not "
        "match host %s (wrong-arch binary, e.g. from the x86_64 source tarball)",
        path,
        e_machine,
        platform.machine(),
    )
    return False


def find_omega_binary() -> Optional[str]:
    """Locate the omega_factor worker binary (deps/ or PATH)."""
    from utils.helpers import resource_path

    machine = (platform.machine() or "").lower()
    suffix = "-aarch64" if machine in ("aarch64", "arm64") else ""
    names = [f"omega_factor{suffix}"] if suffix else []
    names.append("omega_factor")

    candidates = []
    for name in names:
        candidates.append(resource_path(os.path.join("deps", name)))
    # Module-relative fallback (resource_path keys off sys.argv[0]): src/core/ -> src/deps/.
    src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in names:
        candidates.append(os.path.join(src_dir, "deps", name))

    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            if not _candidate_arch_ok(cand):
                continue
            # resource_path() returns a Path; callers build argv lists and
            # join them with str flags, so normalize to str here (the
            # 21:49 crash in assella_20261210_214732.log was exactly this).
            return str(cand)
    found = shutil.which("omega_factor")
    if found and _candidate_arch_ok(found):
        return found
    return None


def normalize_download_engine(raw: Optional[str]) -> str:
    """Normalize persisted engine names to ENGINE_OMEGA or ENGINE_DDM."""
    val = str(raw or "").strip().lower()
    if val in (ENGINE_DDM, "ddm", "legacy", "depotdownloader_mod"):
        return ENGINE_DDM
    if val in (ENGINE_OMEGA, "omega", "rust", "default"):
        return ENGINE_OMEGA
    return DEFAULT_DOWNLOAD_ENGINE


def get_selected_download_engine(settings=None) -> str:
    """Return the user-configured download engine (`omega_factor` by default).

    Honours explicit ``download_engine`` first; otherwise falls back to legacy
    ``use_omega_factor`` if explicitly written; otherwise defaults to
    ``DEFAULT_DOWNLOAD_ENGINE`` (``omega_factor``).
    """
    try:
        if settings is None:
            from utils.settings import get_settings

            settings = get_settings()
        explicit = settings.value("download_engine", None)
        if explicit is not None and str(explicit).strip() != "":
            return normalize_download_engine(str(explicit))
        legacy = settings.value("use_omega_factor", None)
        if legacy is not None:
            if isinstance(legacy, str):
                use_omega = legacy.strip().lower() in ("true", "1", "yes")
            else:
                use_omega = bool(legacy)
            return ENGINE_OMEGA if use_omega else ENGINE_DDM
    except Exception as err:
        logger.debug(f"[DownloadEngine] Could not read download_engine setting: {err}")
    return DEFAULT_DOWNLOAD_ENGINE


def set_selected_download_engine(settings, engine: str) -> str:
    """Persist ``download_engine`` cleanly and keep ``use_omega_factor`` synced."""
    norm = normalize_download_engine(engine)
    settings.setValue("download_engine", norm)
    settings.setValue("use_omega_factor", norm == ENGINE_OMEGA)
    return norm


def resolve_active_omega_binary(settings=None, binary_finder=None) -> Optional[str]:
    """Return executable path to omega_factor iff omega is selected and present."""
    if get_selected_download_engine(settings) != ENGINE_OMEGA:
        return None
    finder = binary_finder or find_omega_binary
    return finder()


def select_depot_download_task(settings=None, binary_finder=None):
    """Return OmegaDownloadTask when omega is active and available, else DownloadDepotsTask."""
    from core.tasks.download_depots_task import DownloadDepotsTask

    try:
        engine = get_selected_download_engine(settings)
        if engine == ENGINE_OMEGA:
            finder = binary_finder or find_omega_binary
            if finder():
                from core.tasks.omega_download_task import OmegaDownloadTask

                logger.info("[DownloadEngine] Using omega_factor engine (default)")
                return OmegaDownloadTask()
            logger.warning(
                "[DownloadEngine] omega_factor is selected but binary was not found; "
                "falling back to DepotDownloaderMod"
            )
    except Exception as err:
        logger.warning(
            f"[DownloadEngine] omega_factor selection failed ({err}); "
            "falling back to DepotDownloaderMod"
        )
    return DownloadDepotsTask()
