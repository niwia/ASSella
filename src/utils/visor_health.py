"""Pure health evaluation for the main-window visor badge.

This module intentionally has no Qt imports and performs no I/O. The UI
collects a snapshot of the Steam/SLS state and passes it here; tests can
exercise every branch without a display, a Steam process, or monkeypatching.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Tuple


@dataclass(frozen=True)
class HealthIssue:
    """A problem contributed by a health source.

    ``severity`` is "warning" or "error"; errors are listed first in the
    tooltip so an actionable failure is not buried under warnings.
    """

    source: str
    message: str
    severity: str = "warning"


@dataclass(frozen=True)
class VisorHealthStatus:
    """Everything the visor needs to render one health state."""

    state: str
    label: str
    tooltip: str
    issues: Tuple[HealthIssue, ...] = ()


def _issue(source: str, message: str, severity: str = "warning") -> HealthIssue:
    return HealthIssue(source=source, message=message, severity=severity)


def _order_issues(issues: Iterable[HealthIssue]) -> list[HealthIssue]:
    # Stable sort: errors first, then warnings in their original order.
    return sorted(issues, key=lambda issue: 0 if issue.severity == "error" else 1)


def evaluate_visor_health(
    *,
    sls_detected: bool,
    version_ok: bool,
    config_ok: bool,
    sls_api_enabled: bool,
    steam_running: bool,
    sls_process_active: bool,
    watcher_dead: bool,
    checking: bool = False,
    version_label: str = "",
    extra_issues: Iterable[HealthIssue] = (),
) -> VisorHealthStatus:
    """Evaluate the health badge from an explicit state snapshot.

    Steam being offline is not a health failure by itself. The Steam and
    SLSsteam badges already report "Offline"; Health is about whether the
    SLS installation and configuration are ready for the next launch.
    """
    external = tuple(extra_issues)

    if checking and not external:
        return VisorHealthStatus(
            state="checking",
            label="Checking...",
            tooltip="Checking System & SLS Health status...",
        )

    issues: list[HealthIssue] = []
    if not checking:
        if not sls_detected:
            issues.append(_issue("sls_binary", "SLSsteam binary not found", "error"))
        elif not version_ok:
            if version_label:
                issues.append(_issue(
                    "sls_version",
                    f"SLSsteam update available ({version_label})",
                ))
            else:
                issues.append(_issue("sls_version", "SLSsteam outdated"))

        if not config_ok:
            issues.append(_issue("sls_config", "SLS config needs repair/resync"))

        if not sls_api_enabled:
            issues.append(_issue(
                "sls_api",
                "SLS Native API disabled in settings",
            ))
        elif not sls_process_active and steam_running:
            issues.append(_issue(
                "sls_injection",
                "SLS process not injected into Steam",
            ))

        if watcher_dead:
            issues.append(_issue(
                "sls_watcher",
                "SLS filewatcher crashed (Restart Steam)",
                "error",
            ))

    issues.extend(external)
    issues = _order_issues(issues)

    if issues:
        tooltip = (
            "Health: Attention required\n"
            + "\n".join(f"• {issue.message}" for issue in issues)
            + "\n\nClick to open Health settings."
        )
        return VisorHealthStatus(
            state="attention",
            label="Attention",
            tooltip=tooltip,
            issues=tuple(issues),
        )

    lines = [
        "Health: Good",
        "• SLSsteam Binary: Detected",
    ]
    if version_label:
        lines.append(f"• SLSsteam Version: Up to date ({version_label})")
    else:
        lines.append("• SLSsteam Version: Up to date")
    lines.append("• SLS Config: Optimal")
    if steam_running:
        lines.append("• SLS Native API: Active")
    else:
        lines.append("• SLS Native API: Enabled (Steam offline)")
        lines.append("• Steam: Offline (SLS not injected)")
    lines.extend(("", "Click to open Health settings."))

    return VisorHealthStatus(
        state="good",
        label="Good",
        tooltip="\n".join(lines),
    )
