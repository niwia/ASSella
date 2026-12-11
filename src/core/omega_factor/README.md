# omega_factor

Modern Steam depot download engine — a from-scratch successor to the
download core of DepotDownloaderMod, built library-first in Rust.

It takes caller-supplied depot manifests + hex depot keys (the
DepotDownloaderMod contract) and downloads depots from Steam's CDN with:

- **Scored CDN pool & adaptive timeouts** — network-fingerprinted
  directory cache (10-min TTL + stale-if-error), persisted host EWMA
  throughput & latency hints, adaptive per-attempt deadlines, exponential
  cooldown with `Retry-After`, and per-`(server, depot)` auth marks.
- **Lazy CDN auth token broker** — when `401/403` hits, lazily opens one
  anonymous CM session via `steamroom`, mints and caches a `(depot, host)`
  CDN token, and retries that host once before rotating away. With
  `-proxy` set, the CM connection is tunneled through the same proxy
  (SOCKS5/HTTP CONNECT → TLS → WebSocket; verified live).
- **End-game hedging** — a chunk slower than `2×` its host's latency
  EWMA is duplicated onto a second host (max 2 concurrent hedges, no
  proxy), loser cancelled; wire bytes count received bytes honestly,
  including duplicates and failed attempts.
- **Global dedup & bounded pipelining** — omega_factor's own scheduler
  pipelines up to 32 files per depot (48-chunk sliding window per file),
  shares one job-global chunk deduplication cache (cross-depot in-flight
  coalescing with error isolation + 32-entry/32-MiB plaintext LRU), coalesces
  disk reuse copies, and runs crypto/verify on a bounded CPU pool.
- **Live control & AIMD** — cooperative pause/resume, cancellation, a
  dynamically resizable global concurrency gate (with optional `-auto-downloads`
  AIMD controller), and a token-bucket speed limit, all without killing
  or freezing the process.
- **Append-only CRC-framed journal** (`.omega/journal.log`) —
  pure-Rust, crash-safe file/depot/job records with compaction on clean
  job finish. Reruns without `-validate` fast-skip files matching
  journaled `(size, mtime_ns)`; pass `-validate` to force full SHA-1
  re-verification of every file on disk.
- **Multi-depot jobs** — depots run concurrently sharing one fetcher,
  one pool, one dedup cache, and isolated `.omega/staging/{depot}` dirs.
- **Delta reuse** — previous installs (`.DepotDownloader/depot.json` +
  saved manifests, or ASSella's `.DepotDownloader/{depot}_{gid}.manifest`
  sidecars) provide chunk-layout reuse and stale-file removal.
- **Typed events with honest counters** — a small serde enum streamed as
  NDJSON in machine mode; `progress` separates assembled bytes,
  job-global wire bytes, local `verified_bytes` (SHA-1 hash passes),
  `reused_bytes`, and `planned_wire_bytes`, and each file emits a
  `FilePlan` with its exact fetch wire cost. Speed/ETA consumers should
  rate wire bytes during fetching only — never fold verify time in.
- **Resumable jobs** — every run persists `.omega/job.json` (keys and
  proxy credentials stripped; key SHA-1 fingerprints verify on resume)
  alongside the journal. `omega_factor incomplete -dir <out>` lists
  depots a previous run started but never finished;
  `omega_factor resume -dir <out> -depotkeys <file>` respawns the job
  from staging/journal state. In `--machine` mode, stdin EOF cancels
  cleanly (staging preserved) instead of orphaning the worker.
- **ASSella/DDM compat artifacts** — on depot success, flat
  `.DepotDownloader/{depot}_{gid}.manifest` + raw-SHA-1 `.manifest.sha`
  sidecars are written next to the native `depot.json` state, matching
  what ASSella's update-check/verify/delta-seeding already reads.
- **Workshop input** — `-ugc <id>` mirrors the old DDM invocation
  contract used by ASSella's workshop task: depot defaults to `-app`,
  manifest GID comes from `-manifest` or the manifest's own metadata,
  keys use the usual `depotid;hex` file (depot = consumer app id).

Manifest parsing, chunk decryption/decompression, install state, filtering,
server discovery, scored pool, fetcher, scheduler, chunk dedup, planner,
journal, and both CLIs are omega-owned. `steamroom` / `steamroom-client`
(MIT OR Apache-2.0) provide the anonymous CM session/token-minting layer.
See `SPIKE.md` for the historical foundation evaluation and benchmark data.

## Installation safety and recovery

- One writer per installation: an OS-held `.omega/install.lock` lease rejects
  competing workers with `install_busy`; process exit releases the lease.
  Duplicate depot IDs in one request are rejected before creating state.
- Linux content access resolves parent directories with `openat2(BENEATH |
  NO_MAGICLINKS)` and pins directory handles for reads, promotion and pruning.
  This requires Linux 5.6+ and `/proc/self/fd`. Relative internal directory
  symlinks are supported; escaping links and aliases into private namespaces
  are rejected. Private state/staging directories never follow symlinks.
- Empty files use atomic inode replacement too. New content files use normal
  `0666 & ~umask` creation permissions, with executable flags reconciled on
  promotion; private state/index files stay owner-only (`0600`). Existing
  unchanged files and resumed staging inodes retain their established modes.
  Mutable staging/journal files must be single-link regular files, and
  permission reconciliation refuses to chmod a shared hard-linked inode.
  `-non-atomic` does not bypass those guards.
- Ownership includes installed depots outside the current request and compares
  resolved destinations, so stale aliases cannot delete retained files. New
  depots take precedence in request order; persisted overlay order survives
  subset resumes and updates. Conflicting aliases within one depot are rejected,
  including dangling aliases resolved by creating another requested parent.
  Planning never creates or repairs unrequested sibling directories; missing
  or non-directory sibling parents do not block unrelated updates.
- Old deletion candidates are persisted in `depot.json` before content changes.
  Native recorded file declarations, not optional delta caches, authorize
  deletions. Missing or mismatched caches cannot invent paths to remove or
  prevent cleanup of recorded obsolete files. Cached identity metadata must
  match its depot/manifest filename before reuse or legacy ownership recovery.
  Completion is journaled only after required manifests/configuration and
  pruning are committed. Depot metadata/pruning failures remain discoverable
  and resumable, including a failure after the new manifest ID was saved.
- Untracked legacy sidecars conservatively defer pruning (with a stderr warning)
  and retain pending deletions. Include those depots in a job to establish their
  ownership before destructive cleanup. Selective/filelist jobs also retain
  pending deletions for a later full-depot reconciliation. Corrupt native
  configuration is never silently overwritten with an empty configuration.
  A tracked legacy sibling without a `files` declaration still needs its valid
  saved key and cached manifest. If either is missing or corrupt, the error
  names that depot/manifest and explains how to recover: include the affected
  sibling in a full update/verify with its manifest and key. Verifying only
  the other depots cannot repair that ownership record.
- A formerly proxied job cannot resume directly without explicit
  `-allow-direct-resume` consent; otherwise re-supply `-proxy`.

These safeguards do not make a whole multi-file update transactional: while a
job is incomplete, installed files may be a mixture of old and new versions.
Keep the game closed during updates. Power-loss/filesystem fault testing and
large-depot performance validation remain important release gates.

## Build

```sh
cargo build --release
# static musl binaries (x86_64 + aarch64) — see SPIKE.md for the zig recipe
```

## Human CLI

```sh
omega_factor -app 480 -depot 481 -manifest 3183503801510301321 \
  -manifestfile 481_3183503801510301321.manifest \
  -depotkeys keys.txt -dir ./out
```

`keys.txt` lines are `depot_id;<64-char hex key>` (the DepotDownloaderMod
format). `-manifestfile` accepts one file per depot, or a directory of
`<depot>_<gid>.manifest` files. Useful extras: `-cellid`, `-use-lancache`
(ignored when `-proxy` is set), `-cdn-server http://host:port` (repeatable),
`-proxy socks5h://…`, `-auto-downloads`, `-non-atomic`, `-validate`,
`-filelist`.

Manifest listing without downloading:

```sh
omega_factor list -depot 481 -manifestfile 481_....manifest -depotkeys keys.txt
omega_factor list … --json
omega_factor servers   # print the CDN directory for your cell
```

## Machine mode (embedding contract)

```sh
omega_factor --machine -app … -depot … -manifestfile … -depotkeys … -dir …
```

- stdout: one `OmegaEvent` JSON object per line
  (`job_started`, `depot_started`, `progress`, `chunk_completed`,
  `file_completed`, `file_skipped`, `file_removed`, `chunk_failed`,
  `depot_finished`, `depot_failed`, `job_finished`).
- stdin: JSON control commands, applied live:
  `{"cmd":"pause"}`, `{"cmd":"resume"}`, `{"cmd":"cancel"}`,
  `{"cmd":"set_concurrency","value":N}`,
  `{"cmd":"set_speed_limit","value":bytes_per_sec}`.
- There is **no daemon**: the embedding application owns job lifecycle
  (one worker process = one job). Exit codes: `0` success,
  `2` at least one depot failed, `1` usage/config/engine error.

## Library use

```rust
use omega_factor::{run_job, Control, DepotSpec, JobRequest, ServerSource};

let mut req = JobRequest::new(480, "./out".into());
req.depots = vec![DepotSpec {
    depot_id: 481,
    manifest_id: 3183503801510301321,
    manifest_path: "481_3183503801510301321.manifest".into(),
    key_hex: /* 64 hex chars */ String::new(),
}];
let control = Control::new(16);
let (tx, mut rx) = tokio::sync::mpsc::channel(4096);
let job = tokio::spawn(async move { run_job(req, control.clone(), tx).await });
while let Some(event) = rx.recv().await { /* drive UI */ }
let report = job.await.unwrap()?;
```

## Tests

```sh
cargo test                                    # offline: journal, CDN, wiremock end-to-end
OMEGA_LIVE_MANIFEST=… OMEGA_LIVE_KEY=… \
  cargo test --test live -- --ignored         # Spacewar vs real Steam CDN
```

## Roadmap (deliberately deferred)

- Session layer beyond token minting: PICS app-info, manifest request
  codes, server-side depot keys, branch resolution, and workshop/pubfile
  *resolution* (omega accepts provider-resolved workshop manifests via
  `-ugc`; resolving them itself is future work). (Anonymous CDN
  auth-token minting already ships — see Features — and is the seam the
  rest of the session layer plugs into.)
- Chunk-level journal records inside huge multi-GB files (v1 already
  journals file/depot/job completions and reuses partial `.part` chunks
  in place on crash/cancel).
- Job-global buffered-byte, active-file and descriptor budgets (current
  scheduling windows are per-file/per-depot, not a whole-job RSS ceiling).
- Cancellation checkpoints inside long local hash/copy operations; network
  discovery and token waits are cancellable, token brokers have a 60-second
  outer deadline, and failed depots cancel paused sibling fetches.
- Versioned worker capabilities, structured error codes and control
  acknowledgements; existing ASSella integration continues using typed events
  and the current stdin controls.
- Systematic process-kill/power-loss injection, parser fuzzing and sustained
  large-depot interleaved comparisons with DDM.

## License

MIT OR Apache-2.0 (see crate metadata). Steam depot content itself is
Valve's; manifests/keys are caller-supplied inputs.
