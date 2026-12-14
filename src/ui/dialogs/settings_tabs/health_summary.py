"""Qt-free health summary decisions for the Health settings tab.

The banner shows one of four kinds -- "ok", "warn", "error", or
"neutral" while checks are pending -- plus a title and a bullet list.
Keeping the wording and ordering here (no Qt imports) lets the rules be
tested directly; the tab only reads the tiles and paints the result.
"""

from __future__ import annotations

from typing import Optional

# A tile reading is (state, text, present) as the tab extracts it.
Tile = tuple[str, str, bool]


def evaluate_health_summary(
    binary: Optional[Tile] = None,
    version: Optional[Tile] = None,
    process: Optional[Tile] = None,
    pysocks_text: str = "",
    config_text: str = "",
) -> tuple[str, str, str]:
    """Return ``(kind, title, detail)`` for the summary banner.

    Honest by construction: green only when binary, version and process are
    all "ok". Every independent non-ok tile (plus the PySocks/config
    findings, when present) is listed -- a real problem must not hide
    behind whichever check happened to be evaluated first -- while
    pending ("Checking...") tiles stay neutral instead of being dressed
    up as failures, and a healthy trio still reads "All systems go".

    ``kind`` matches the banner palette: "ok", "warn", "error", or
    "neutral" (pending/unknown).
    """
    bin_state, bin_text, bin_present = binary if binary is not None else ("neutral", "", False)
    ver_state, ver_text, ver_present = version if version is not None else ("neutral", "", False)
    proc_state, proc_text, proc_present = process if process is not None else ("neutral", "", False)

    # (source, kind, message, single-issue title); kind follows the banner
    # palette: "error"/"warn" are problems, "neutral" is pending/unknown.
    issues: list[tuple[str, str, str, str]] = []

    bin_missing = bin_present and (bin_state == "error" or bin_text == "Not Detected")
    if not bin_present:
        pass  # counted once as "status unknown" below
    elif bin_missing:
        issues.append((
            "binary", "error",
            "SLSsteam not detected. Install SLSsteam with h3adcrab below, then Refresh.",
            "SLSsteam not detected",
        ))
    elif bin_text.startswith("Checking"):
        issues.append((
            "binary", "neutral",
            "Checking for the SLSsteam binary…",
            "Checking SLSsteam…",
        ))
    elif bin_state != "ok":
        issues.append((
            "binary", "neutral",
            "SLSsteam binary status unknown. Refresh to check again.",
            "SLSsteam status unknown",
        ))

    if not ver_present:
        pass  # counted once as "status unknown" below
    elif ver_text.startswith("Checking"):
        issues.append((
            "version", "neutral",
            "Checking the SLSsteam version…",
            "Checking SLSsteam…",
        ))
    elif ver_state == "warn":
        issues.append((
            "version", "warn",
            "SLSsteam update available. Run h3adcrab below to update.",
            "SLSsteam update available",
        ))
    elif ver_state == "error":
        issues.append((
            "version", "error",
            "SLSsteam version could not be confirmed. Refresh to check again.",
            "Version not confirmed",
        ))
    elif ver_state != "ok" and not (bin_missing and ver_text == "Not Installed"):
        # Neutral answers (Unverified / Headcrab / Unknown / a contradictory
        # Not Installed) mean the version could not be confirmed; binary
        # missing already explains a plain Not Installed.
        issues.append((
            "version", "warn",
            "SLSsteam version could not be confirmed. Refresh to check again.",
            "Version not confirmed",
        ))

    if not proc_present:
        pass  # counted once as "status unknown" below
    elif proc_text.startswith("Checking"):
        issues.append((
            "process", "neutral",
            "Checking the SLSsteam process…",
            "Checking SLSsteam…",
        ))
    elif proc_state == "warn" or (proc_state != "ok" and not bin_missing):
        # A neutral Inactive next to a missing binary is the same finding
        # restated; a warn (or any non-ok with a binary) stands on its own.
        proc_msg = (
            "SLSsteam process not running. Start Steam after installing SLSsteam, then Refresh."
            if bin_missing
            else "SLSsteam is not running. Start Steam, then Refresh."
        )
        issues.append(("process", "warn", proc_msg, "SLSsteam is not running"))

    if not (bin_present and ver_present and proc_present):
        issues.append((
            "status", "neutral",
            "SLSsteam status unknown. Refresh to check the SLSsteam status again.",
            "SLSsteam status unknown",
        ))

    # Independent findings that live outside the three tiles.
    if pysocks_text:
        issues.append(("pysocks", "warn", pysocks_text, "PySocks missing"))
    if config_text.startswith("[!]"):
        cfg_detail = config_text[3:].strip()
        issues.append((
            "config", "warn",
            f"SLS config needs repair/resync: {cfg_detail}" if cfg_detail
            else "SLS config needs repair/resync.",
            "SLS config needs repair",
        ))

    problems = [issue for issue in issues if issue[1] in ("error", "warn")]
    pending = [issue for issue in issues if issue[1] == "neutral"]

    if not issues:
        kind = "ok"
        title = "All systems go"
        if ver_text == "Up to date!":
            detail = "SLSsteam is detected, up to date and running."
        else:
            detail = "SLSsteam is detected and running."
    else:
        detail = "\n".join(f"• {message}" for _src, _k, message, _t in issues)
        if any(k == "error" for _s, k, _m, _t in problems):
            kind = "error"
        elif problems:
            kind = "warn"
        else:
            kind = "neutral"
        if len(problems) == 1 and not pending:
            title = problems[0][3]
        elif problems:
            title = f"{len(problems)} health issue(s) need attention"
            if pending:
                title += " — still checking"
        elif any("Checking" in message for _s, _k, message, _t in pending):
            title = "Checking SLSsteam…"
        else:
            title = "SLSsteam status unknown"

    return kind, title, detail
