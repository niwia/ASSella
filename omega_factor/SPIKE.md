# omega_factor spike findings (2026-12-10)

Gate evaluation performed before committing to a foundation. All commands
were run on the same host (AMD Custom APU 0405 — Steam Deck class CPU).

## Foundations built and tested

| Candidate | Build | Tests | Mod-mode fit |
|---|---|---|---|
| `enXov/steam-depot-downloader-mod` (Rust, GPL-2.0) | ✅ clean | 40 offline tests pass; 2 live Spacewar tests pass tokenless against real CDN (3.6 s) | Exact semantics (supplied manifest+key, no login) — but 401/403/404 are **depot-fatal** (`src/cdn/client.rs`), round-robin pool only, no cell_id/proxy/filelist/workshop, wipes staging each run |
| `landaire/steamroom` + `steamroom-client` (Rust, MIT/Apache-2.0) | ✅ `cargo check` clean (59 s) | upstream suite not run in spike | `DepotJob::download(&manifest, fetcher)` takes caller-supplied manifest + `DepotKey` + a custom `ChunkFetcher` trait object — **Mod mode needs no fork surgery**. Ownership/PICS/key-fetch live in their CLI layer, which we don't use. Their `CdnServer` is `#[non_exhaustive]` with no public constructor, so omega_factor implements its own directory+fetcher instead of reusing their `CdnClient` |

Decision: **steamroom-client's `DepotJob` as the planning/assembly core**
(published crates.io 0.3.0, pinned via Cargo.lock), omega_factor's own
CDN discovery + scored fetcher + orchestration + journal + CLIs on top.
Alternatives noted for the session layer later: `steam-vent` (raw
CM/auth Connection, MIT — high-level depot APIs are an explicit
non-goal) and `steamkit-rs` (claims a complete SteamKit2 port — unverified).

## Live end-to-end (Spacewar depot 481, tokenless, real CDN)

| Tool | Wall time | Notes |
|---|---|---|
| Current DepotDownloaderMod DLL (`dotnet DepotDownloader.dll`) | 11.4 s | includes .NET startup + anonymous Steam login |
| omega_factor 0.1.0 | 6.1 s fresh; 0.5 s verify-rerun (0 wire bytes) | no login; public directory + tokenless chunks |

Small-depot numbers are latency/startup dominated; they are not a bulk
throughput claim.

### Interleaved rerun (2026-12-10, after the correctness queue)

Alternating fresh-directory runs (omega/DDM/DDM/omega/omega/DDM) against
the live CDN to cancel edge-cache warmth drift, Spacewar depot 481:

| Tool | Runs (s) | Median |
|---|---|---|
| DepotDownloaderMod DLL | 6.81, 6.36, 6.15 | **6.36 s** |
| omega_factor (cold dir cache, round 0) | 2.43 | — |
| omega_factor (warm dir cache) | 0.97, 0.97 | **0.97 s** |

Cold-vs-cold is ~2.4 s vs ~6.5 s: the gap is .NET startup + per-run
anonymous login + directory fetch, not bulk throughput (the depot is
1.9 MB). No large-depot interleaved A/B exists yet; the readings below
are sequential single runs from the 2026-12-10 session and should be
treated as indicative, not comparative proof:

| Workload | Reading |
|---|---|
| App 1163740 (57.9 MB, cold dir cache) | omega 7.18 s / 54.7 MB RSS vs DDM 7.42 s / 153.8 MB RSS |
| App 1163740 (warm dir cache + EWMA hints) | omega 3.77 s / 52.4 MB RSS (slow edge avoided via persisted hints) |
| App 3493544 (319.7 MB, 16 symlinks) | omega 9.04 s / 66.5 MB RSS, 0 retries |
| App 3493544 stat-hint rerun (`verify=false`) | 0.015 s, 46/46 files skipped |
| App 3493544 `-validate` rerun | 0.212 s, full SHA-1, 0 network calls |

## LZMA decoder benchmark (Deck APU, single thread, release)

16 MiB corpus at ~4× ratio, .xz preset 6 (Steam VZ chunks are raw LZMA1
with per-chunk props; decode path in steamroom uses `lzma-rs`):

| Decoder | Throughput |
|---|---|
| C liblzma via `xz2` | 1517 MB/s |
| pure-Rust `lzma-rs` (current) | 269 MB/s (~5.6× slower) |

Verdict: relative gap is real but absolute pure-Rust throughput is far
above what 4 parallel decoders need on a Steam Deck (≫1 Gbps LAN).
Ship pure-Rust; revisit a `liblzma` feature only if profiling on
LZMA-heavy legacy depots shows CPU saturation.

## Static musl builds (proven)

Both `x86_64-unknown-linux-musl` (11 MB, runs) and
`aarch64-unknown-linux-musl` (8.9 MB) static-pie binaries build with
zig cc as the C cross-compiler/linker. Required recipe details:

- `RUSTFLAGS="-C target-feature=-crt-static"` (let zig provide crt/libc;
  Rust self-contained crt1 collides with zig's own)
- CC/CXX/AR/RANLIB + `CARGO_TARGET_<TRIPLE>_LINKER` pointing at zig
  wrappers that translate Rust `--target=<triple>` args to zig
  `-target <arch>-linux-musl` and drop `--fix-cortex-a53-843419`
- `rustup target add aarch64-unknown-linux-musl x86_64-unknown-linux-musl`

Note the dep tree still contains C components (`aws-lc-sys` via rustls
feature unification, `ring`, `zstd-sys`) — the musl story therefore goes
through zig, which the spike proves workable. No SQLite/`rusqlite` was
added; the journal is a pure-Rust CRC-framed append log.

## Scope decisions taken

- **No daemon**: library + single-job stdio worker only; callers own
  job queue/lifecycle. Machine protocol keeps job IDs/event shapes so a
  daemon remains possible later without breaking the wire format.
- **One package** (lib + bin), modules `cdn`, `fetcher`, `engine`,
  `journal` internally; crate extraction deferred until boundaries
  stabilize.
- **Journal v1** records job/depot/file lifecycle; resume correctness
  rides on DepotJob verify/reuse planning (same as DDM today), with the
  journal as audit/restart evidence. Chunk-level records are roadmap.
