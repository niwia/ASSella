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

from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple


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
