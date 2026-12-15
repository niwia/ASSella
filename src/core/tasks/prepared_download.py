"""Structured prepared-download inputs shared by both download backends.

``DownloadDepotsTask._prepare_downloads`` captures every per-depot input
it resolves (manifest GID/file, keys file, size, validate/branch/route
flags, selective filelist, requested cell, DDM launch policy) into these
plain immutable records instead of only shaping DepotDownloaderMod argv.

Consumers:

- The DDM backend renders its exact legacy argv from the records at its
  own edge (``PreparedDepot.to_ddm_argv`` / ``PreparedDownload.commands``,
  reached via the legacy three-way unpack in ``DownloadDepotsTask.run``).
- The Omega backend consumes the records directly for its worker argv,
  durable manifest snapshots, keys path, and install intent; it never
  reverse-parses DDM argv.

The records are in-memory only: nothing here is persisted, and the
credential-bearing ``proxy_url`` field is excluded from ``repr`` so a
record can never leak it into a log line by accident.
"""

import logging
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedDepot:
    """One validated depot's prepared inputs, in selection order."""

    depot_id: str
    manifest_id: Optional[str] = None
    manifest_file_path: Optional[str] = None
    depot_keys_path: Optional[str] = None
    download_dir: str = ""
    size: int = 0
    validate: bool = False
    # Non-"public" branch to pass to DDM, else None. The Omega worker
    # argv has never carried a branch flag and still does not.
    branch: Optional[str] = None
    # Effective (render-ready) route flags captured at prep time: each
    # already accounts for the prep-time proxy, exactly as the legacy
    # argv presence did.
    use_lancache: bool = False
    probe_cdn: bool = False
    login_id: int = 0
    # Requested download region; 0 = auto (no -cellid rendered).
    cell_id: int = 0
    filelist_path: Optional[str] = None
    # DDM fixed concurrency; None on the Omega prep path, where the
    # worker's internal defaults are staged by the Omega builder instead.
    max_downloads: Optional[int] = None
    # Prep-time proxy, render-ready for DDM only. In-memory transport
    # state, like the legacy argv it replaces: never persisted and
    # excluded from repr so it cannot reach a log line.
    proxy_url: Optional[str] = field(default=None, repr=False)

    def to_ddm_argv(self, dotnet_cmd: str, dll_path: str, app_id: str) -> List[str]:
        """Render the exact legacy DepotDownloaderMod argv for this depot.

        Flag order is byte-for-byte the order prep historically built:
        identity/manifest/keys, ``-max-downloads`` (DDM policy only,
        inserted before ``-dir``), dir, validate, branch, lancache,
        proxy, probe-cdn, loginid, cellid, filelist.
        """
        cmd = [
            dotnet_cmd,
            dll_path,
            "-app",
            str(app_id),
            "-depot",
            str(self.depot_id),
            "-manifest",
            str(self.manifest_id),
            "-manifestfile",
            str(self.manifest_file_path),
            "-depotkeys",
            str(self.depot_keys_path),
        ]
        if self.max_downloads is not None:
            cmd += ["-max-downloads", str(self.max_downloads)]
        cmd += ["-dir", self.download_dir]
        if self.validate:
            cmd.append("-validate")
        if self.branch:
            cmd += ["-branch", str(self.branch)]
        if self.use_lancache:
            cmd.append("-use-lancache")
        if self.proxy_url:
            cmd += ["-proxy", str(self.proxy_url)]
        if self.probe_cdn:
            cmd.append("-probe-cdn")
        cmd += ["-loginid", str(self.login_id)]
        if self.cell_id and int(self.cell_id) > 0:
            cmd += ["-cellid", str(self.cell_id)]
        if self.filelist_path:
            cmd += ["-filelist", str(self.filelist_path)]
        return cmd


@dataclass(frozen=True)
class PreparedDownload:
    """A whole job's prepared inputs: valid depots, skips, and render context."""

    depots: Tuple[PreparedDepot, ...] = ()
    skipped_depots: Tuple[str, ...] = ()
    app_id: str = ""
    download_dir: str = ""
    # DDM render context (the literal "dotnet" name on the Omega prep
    # path, which never executes these commands).
    dotnet_cmd: str = "dotnet"
    dll_path: str = ""

    @property
    def keys_path(self) -> Optional[str]:
        """First depot's keys file (prep shares one per-attempt file)."""
        for depot in self.depots:
            if depot.depot_keys_path:
                return depot.depot_keys_path
        return None

    @property
    def depot_sizes(self) -> List[int]:
        """Per-depot sizes aligned 1:1 with ``depots`` (skips excluded)."""
        return [int(depot.size or 0) for depot in self.depots]

    @property
    def commands(self) -> List[List[str]]:
        """Legacy DDM argv per depot, rendered on demand at the DDM edge."""
        return [
            depot.to_ddm_argv(self.dotnet_cmd, self.dll_path, self.app_id)
            for depot in self.depots
        ]

    @property
    def manifests_by_depot(self) -> Dict[str, str]:
        """depot_id -> manifest GID for records carrying a real GID."""
        return {
            str(depot.depot_id): str(depot.manifest_id)
            for depot in self.depots
            if depot.manifest_id and str(depot.manifest_id) not in ("0", "")
        }

    def __iter__(self) -> Iterator:
        """Legacy three-way unpack: ``commands, skipped_depots, depot_sizes``.

        Lets existing DDM-edge callers/tests that unpack the historical
        ``_prepare_downloads`` tuple keep working unchanged; the Omega
        backend reads the structured fields above instead.
        """
        yield self.commands
        yield list(self.skipped_depots)
        yield self.depot_sizes


@dataclass(frozen=True)
class DownloadPlanPreview:
    """Read-only pre-download plan summary from ``omega_plan``.

    Byte fields mirror the Rust ``PlanReport`` JSON names. ``unknown_legacy``
    carries depot ids as strings (the Rust side emits u32s; coerced here).
    """

    fetch_wire_bytes: int
    total_bytes: int
    reused_bytes: int
    skipped_bytes: int
    staging_peak_bytes: int
    would_remove: Tuple[str, ...] = ()
    pruning_deferred: bool = False
    unknown_legacy: Tuple[str, ...] = ()


def format_plan_preview_line(preview: DownloadPlanPreview) -> str:
    """One-line human summary of a plan preview for progress/dialog text."""
    from utils.text_format import format_size

    base = f"Plan: {format_size(preview.fetch_wire_bytes)} to download"
    clauses = []
    if preview.reused_bytes > 0:
        clauses.append(f"{format_size(preview.reused_bytes)} reused locally")
    if preview.skipped_bytes > 0:
        clauses.append(f"{format_size(preview.skipped_bytes)} up-to-date")
    if preview.would_remove:
        clauses.append(f"{len(preview.would_remove)} old file(s) to remove")
    if preview.pruning_deferred:
        clauses.append("pruning deferred (selective)")
    # Peak staging is shown when it differs from the headline wire number,
    # or when it is the only extra information (fresh install: peak == fetch).
    if preview.staging_peak_bytes > 0 and (
        preview.staging_peak_bytes != preview.fetch_wire_bytes or not clauses
    ):
        clauses.append(f"peak staging: {format_size(preview.staging_peak_bytes)}")
    if clauses:
        return f"{base} ({'; '.join(clauses)})"
    return base


def _preview_int(value) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _preview_strs(value) -> Tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return ()


def _parse_plan_preview(res) -> Optional[DownloadPlanPreview]:
    if not (getattr(res, "ok", False) and isinstance(getattr(res, "data", None), dict)):
        logger.debug(
            f"[PreparedDownload] Plan preview miss kind={getattr(res, 'error_kind', None)} "
            f"detail={getattr(res, 'detail', '')}"
        )
        return None
    data = res.data
    return DownloadPlanPreview(
        fetch_wire_bytes=_preview_int(data.get("fetch_wire_bytes")),
        total_bytes=_preview_int(data.get("total_bytes")),
        reused_bytes=_preview_int(data.get("reused_bytes")),
        skipped_bytes=_preview_int(data.get("skipped_bytes")),
        staging_peak_bytes=_preview_int(data.get("staging_peak_bytes")),
        would_remove=_preview_strs(data.get("would_remove")),
        pruning_deferred=bool(data.get("pruning_deferred", False)),
        unknown_legacy=_preview_strs(data.get("unknown_legacy")),
    )


def run_plan_preview(
    prepared,
    *,
    app_id=None,
    cancel_event=None,
    timeout=3.0,
) -> Optional[DownloadPlanPreview]:
    """Best-effort read-only plan preview over prepared records.

    The default timeout is deliberately short (3s, fail-open): this runs
    synchronously before worker launch, so on slow media a long probe
    would stall startup for no benefit — fresh installs and journal-hit
    updates still preview in milliseconds.

    Returns ``None`` (never raises) when a preview is not applicable or
    the worker call fails: no depots, any depot carrying ``validate``
    (verify jobs already hash everything), a depot without a manifest
    file, or no download dir. Distinct per-depot filelists are unioned
    into one temp file for the single worker invocation.
    """
    try:
        if not prepared or not prepared.depots:
            logger.debug("[PreparedDownload] Plan preview skipped: no prepared depots")
            return None
        depots = list(prepared.depots)
        if any(d.validate for d in depots):
            logger.debug("[PreparedDownload] Plan preview skipped: validate depot(s) present")
            return None
        for d in depots:
            if not d.manifest_file_path:
                logger.debug(
                    f"[PreparedDownload] Plan preview skipped: depot {d.depot_id} has no manifest file"
                )
                return None
        out_dir = prepared.download_dir or depots[0].download_dir
        if not out_dir:
            logger.debug("[PreparedDownload] Plan preview skipped: no download dir")
            return None

        from core.omega_query import omega_plan

        def _call(filelist):
            kw = {}
            keys_path = prepared.keys_path
            if keys_path:
                kw["depotkeys_file"] = keys_path
            return omega_plan(
                out_dir,
                [str(d.depot_id) for d in depots],
                manifest_files=[d.manifest_file_path for d in depots],
                app_id=app_id,
                filelist=filelist,
                validate=False,
                timeout=timeout,
                cancel_event=cancel_event,
                **kw,
            )

        paths = list(
            dict.fromkeys(d.filelist_path for d in depots if d.filelist_path)
        )
        if len(paths) <= 1:
            return _parse_plan_preview(_call(paths[0] if paths else None))

        lines = []
        seen = set()
        for path in paths:
            try:
                text = Path(path).read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                logger.warning(
                    f"[PreparedDownload] Could not read per-depot filelist {path}: {e}; skipping its entries"
                )
                continue
            for line in text.splitlines():
                line = line.strip()
                if line and line not in seen:
                    seen.add(line)
                    lines.append(line)
        with tempfile.TemporaryDirectory() as td:
            union_path = Path(td) / "union_filelist.txt"
            union_path.write_text(
                "".join(f"{line}\n" for line in lines), encoding="utf-8"
            )
            return _parse_plan_preview(_call(str(union_path)))
    except Exception as e:
        logger.debug(f"[PreparedDownload] Plan preview failed: {e}")
        return None
