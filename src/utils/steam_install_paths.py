"""Which on-disk folder is *the* install Steam tracks for an AppID.

A Steam AppID has exactly one folder that Steam launches, updates and
uninstalls, and that folder is named by the ACF's ``installdir``. A scan of
``steamapps/common`` can still find a second folder that claims the same AppID:

* the folder was renamed (by hand, or by a tool that did not rename the ACF),
  and the install that Steam tracks ended up under the new name while a copy
  still names the old one;
* an ACCELA install sat next to a folder Steam created for the same game.

The scanner lists both because both have content and an ACCELA marker. Without
the ACF's own ``installdir`` to decide, whichever folder the filesystem returned
first wins: the library title flips between two spellings on consecutive boots
(each spelling rewrites the SLSsteam AdditionalApps comment, and every write
triggers a watcher reload), and an uninstall can remove the copy Steam does not
track.

This module owns that decision. It is deliberately small and Qt-free so the
scan, the library and the details dialog all ask the same question.
"""

import logging
import os
import re
from typing import Optional, Union

logger = logging.getLogger(__name__)

# The scan records its answer on game_data under these keys:
#   TRACKED_INSTALL_KEY: True (Steam's folder), False (a duplicate/orphan),
#                        None/absent (no ACF, so nothing to compare against).
#   ACF_INSTALL_DIR_KEY: the ACF installdir, when there is one.
TRACKED_INSTALL_KEY = "is_acf_tracked"
ACF_INSTALL_DIR_KEY = "acf_install_dir"

# Anchored to a line start so a quoted key ending in "installdir" elsewhere in
# the file cannot answer for the ACF.
_INSTALLDIR_RE = re.compile(r'^[ \t]*"installdir"[ \t]+"([^"]*)"', re.MULTILINE)


def read_acf_installdir(acf_path: Union[str, os.PathLike]) -> Optional[str]:
    """Return the ``installdir`` an ACF names, or None when it cannot be read.

    A missing value is not an error: Steam writes keyvalues with the value on
    the same line as the key, and this only ever needs that one field.
    """
    try:
        with open(acf_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError as e:
        logger.debug(f"[SteamInstall] Could not read {acf_path}: {e}")
        return None

    match = _INSTALLDIR_RE.search(content)
    if not match:
        return None
    return match.group(1).strip()


def find_library_installdir(
    library_path: Optional[Union[str, os.PathLike]], appid: str
) -> Optional[str]:
    """Return the install folder an AppID's ACF points at inside *library_path*.

    The ACF is looked up by file name, so a renamed folder is reported
    correctly; matching the folder name against ACF contents cannot do that.
    """
    appid_str = str(appid or "").strip()
    if not appid_str or not library_path:
        return None
    acf_path = os.path.join(
        str(library_path), "steamapps", f"appmanifest_{appid_str}.acf"
    )
    if not os.path.isfile(acf_path):
        return None
    return read_acf_installdir(acf_path)


def _same_dir_name(actual: str, expected: str) -> bool:
    """Compare folder names the way the platform's filesystem does.

    Windows folder names are case-insensitive; Linux ones are not, and Steam
    writes the real case into the ACF, so a case-only difference there is a
    genuinely different folder.
    """
    if actual == expected:
        return True
    if os.name == "nt":
        return actual.casefold() == expected.casefold()
    return False


def is_install_tracked_by_steam(
    install_path: Optional[str],
    appid: str,
    library_path: Optional[Union[str, os.PathLike]] = None,
    installdir: Optional[str] = None,
) -> Optional[bool]:
    """Is *install_path* the folder Steam's ACF points at?

    Returns True/False when an ACF answers the question, and None when there is
    no ACF (or no usable installdir) to compare against. Callers must not treat
    None as either answer: a Steam-managed folder with no ACF is an orphan, but
    the absence of an ACF is not by itself evidence. `installdir` lets a caller
    that already parsed the ACF pass the value in instead of re-reading it.
    """
    if not install_path:
        return None
    expected = installdir or find_library_installdir(library_path, appid)
    if not expected:
        return None
    actual = os.path.basename(os.path.normpath(str(install_path)))
    return _same_dir_name(actual, expected)


def describe_untracked_install(
    install_path: str,
    tracked_installdir: Optional[str] = None,
    tracked_path: Optional[str] = None,
) -> str:
    """One explanation a user can act on, naming their folder and Steam's.

    Shown in a tooltip and in the details dialog, so it has to read as a whole
    sentence rather than a fragment of logging text.
    """
    folder = (
        os.path.basename(os.path.normpath(str(install_path)))
        if install_path
        else "this folder"
    )
    tracked = tracked_path or tracked_installdir
    if tracked:
        return (
            f'Steam tracks this game in "{tracked}", not in "{folder}". '
            "This folder is a duplicate or orphaned copy: Steam will not "
            "launch, update or verify it, and the copy it runs is the one in "
            "the tracked folder."
        )
    return (
        f'"{folder}" is a copy of this game that Steam does not track. '
        "Steam launches and updates the folder named by the game's "
        "appmanifest, so changes made here are not seen by Steam."
    )


def untracked_install_badge_tooltip(
    install_path: str,
    tracked_installdir: Optional[str] = None,
    tracked_path: Optional[str] = None,
) -> str:
    """Short tooltip for the library badge (the dialog shows the long form)."""
    detail = describe_untracked_install(install_path, tracked_installdir, tracked_path)
    return f"Duplicate install - open Game Details for the full explanation. {detail}"