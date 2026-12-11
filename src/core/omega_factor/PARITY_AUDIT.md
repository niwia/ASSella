# Omega Factor / DepotDownloaderMod / ASSella parity audit

## Verdict and scope

**Omega is a credible replacement for ASSella's supplied-manifest/supplied-key download path, but the current implementation is not yet demonstrably an equal-or-better replacement across recovery, progress, anonymous authentication, and workshop integration.** There are reproducible defects, not merely missing polish. Sustained throughput superiority has not been established.

Audited source: `d1a67de41ff50eaef13d2ed354edaf7aeb161715`, after the filesystem/ownership fixes in `ba9d478` and `d1a67de`. This investigation does not re-report those repaired issues as outstanding. No production code was changed for this audit.

The legacy comparison uses the **actual shipped** `src/deps/DepotDownloader.dll`, not assumptions about upstream DepotDownloader:

- Assembly: `DepotDownloaderMod`, version `3.4.0.0`.
- SHA-256: `5d3842902598a1259d54e0fc26099670868491cc37c0d82fc6e9fd0957a3f615`.
- Inspected managed metadata and ILSpy-decompiled `Program`, `ContentDownloader`, and `Steam3Session`.
- Audited bundled Omega SHA-256: `3753501ac26d7c92c55a3be79ec5b981155665c527ecaa1f4234102a410cce43`, identical to this checkout's release build.

Evidence labels:

- **Reproduced / worker:** actual bundled worker, disposable installations, synthetic valid encrypted chunks/manifests, loopback HTTP.
- **Reproduced / boundary:** existing Python functions extracted without application imports, or public Rust APIs with a loopback fixture. This proves behavior at that boundary, not a GUI/live-Steam end-to-end scenario.
- **Source-confirmed:** directly established by control flow, but the proposed operational scenario was not executed.
- **Unmeasured:** needs controlled performance testing or live Steam testing.

No live Steam calls, real credentials/configuration access, or prerelease suite were needed for these reproductions. The small Rust probe was compiled with Cargo offline. Previous passing test counts are not evidence that the new scenarios below pass.

## What already works — do not reinvent it

| Capability | Current implementation | Assessment |
|---|---|---|
| ASSella manifest/key preparation | Omega invokes shared legacy preparation with `require_dotnet=False`. | Present; a new resolver is not required for ordinary supplied-input downloads. |
| Anonymous operation | Tokenless transfers avoid CM login; 401/403 can trigger lazy anonymous CM login and CDN-token minting. | Present, with important fallback/recovery defects below. |
| CDN resilience | Scored hosts, adaptive deadlines, bounded attempts, cooldowns, numeric Retry-After, directory caching, optional hedging. | Present; not a blind single-host downloader. |
| Proxy routing | HTTP/SOCKS CDN client and SOCKS/HTTP CONNECT CM tunneling; LAN-cache probing is excluded when proxied. | Present; resume integration and accepted-URL parity need fixes. |
| Verification | Ordinary `-validate` bypasses journal/stat shortcuts and checks existing content. Downloaded chunks and assembled files are validated. | Present; resume overrides and accounting are defective. |
| Reuse/resume | Positional and moved-chunk reuse, shared chunk deduplication, staging indexes, durable journal, file-stat hints. | Present; non-atomic moved reuse is unsafe. |
| Replacement/ownership safety | Default per-file staging/atomic promotion, install lease, installation-wide ownership and durable pruning. | Recent fixes remain valuable. Updates are not whole-install transactions. |
| Controls | Machine protocol, cooperative pause/cancel, adjustable network concurrency/speed, automatic concurrency. | Present; workshop UI and cap/start semantics are incomplete. |
| Selective files | Literals, regex lists, persisted filelist snapshots. | Present; regex case behavior differs from legacy. |
| Workshop | ASSella resolves inputs and can launch Omega without .NET. | Present; batch outcome/registration/control bugs are in the shared wrapper. |
| Packaging | Worker discovery checks architecture; build/release workflows bundle workers. | Present. A stale or incompatible protocol still needs a capability check. |

Primary sources: [`omega_download_task.py`](../tasks/omega_download_task.py), [`engine.rs`](src/engine.rs), [`fetcher.rs`](src/fetcher.rs), [`session.rs`](src/session.rs), [`download_workshop_task.py`](../tasks/download_workshop_task.py), [`download_engine.py`](../download_engine.py), [`build-appimage.yml`](../../../.github/workflows/build-appimage.yml).

### Scope parity is not flag parity

The shipped legacy DLL can resolve app/branch/platform/language/account/workshop inputs and acquire manifests/keys through its session layer. Omega's stated contract is **resolved manifests and keys in, verified files out**. ASSella already supplies those inputs for its supported routes.

It is reasonable not to duplicate legacy's full Steam-account/PICS/ownership CLI inside Omega. It is not reasonable to silently imply those resolver features exist:

- `-branch` does not resolve branch manifests in Omega; ASSella must resolve the correct manifest.
- `-ugc` does not itself resolve a workshop item. With otherwise identical supplied inputs, changing only its numeric value does not select different content.
- `-probe-cdn` is accepted as a no-op; ordinary requests still supply pool measurements.
- `-loginid` is warned as ignored. The warning's claim that no CM session exists is outdated; lazy CM sessions do exist. Passing it to the current dependency alone would not establish anonymous-session isolation.

Sources: [`main.rs:238`](src/main.rs#L238), [`main.rs:344`](src/main.rs#L344), [`session.rs`](src/session.rs). Legacy decompilation: `Program` filelist/options processing and `ContentDownloader.DownloadAppAsync` / `GetDepotInfo`.

## Priority 1 — recovery, privacy, and installed-state correctness

### 1. Startup resume drops the original job's proxy requirement

**Source-confirmed; field loss independently reproduced at the Python boundary.**

Rust's `resume` command correctly refuses a previously proxied job unless given a replacement proxy or explicit direct-resume consent. ASSella's startup resume reconstructs a **fresh download** instead. Discovery retains `proxy_present`, but `build_resume_game_data()` drops it; task-manager routing eventually builds ordinary `--machine -app ...` arguments.

An interrupted proxied job can therefore be resumed directly after stealth is disabled, without enforcing the saved job's separate consent requirement. This is a Python bypass of an existing Rust protection, not an absent Rust protection. No actual leaked traffic was generated by this audit.

There is also the inverse defect: during in-process proxy recovery, choosing **Direct** leads to `_build_resume_argv(..., proxy_url=None)`, which omits `-allow-direct-resume`. Rust correctly rejects the command despite the user's explicit decision. The extracted builder reproduced the omission.

**Fix:** preserve a job-level transport requirement and the explicit recovery decision across both paths. Do not infer consent merely from a missing proxy URL. Pass the consent flag only after that decision; never weaken the worker guard.

**Acceptance:** interrupted proxied job + disabled stealth cannot start network work without a decision; replacement-proxy resume stays proxied; explicit Direct succeeds; cancellation does not fall through to Direct.

Sources: [`omega_resume.py:385`](../omega_resume.py#L385), [`omega_resume.py:537`](../omega_resume.py#L537), [`main_window.py:845`](../../ui/main_window.py#L845), [`task_manager.py:1572`](../../managers/task_manager.py#L1572), [`omega_download_task.py:266`](../tasks/omega_download_task.py#L266), [`omega_download_task.py:615`](../tasks/omega_download_task.py#L615), [`main.rs:653`](src/main.rs#L653).

### 2. Recovery can omit a requested depot that failed before starting

**Reproduced / Python boundary.**

For requested depots A and B, supply journal events:

1. Job starts.
2. B fails during manifest preparation, before `depot_started`.
3. A starts, then fails during transfer.

`_journal_state_for_job()` returns only A as incomplete. Whenever any depot is open, it ignores requested depots that never started/completed. `build_resume_game_data()` then excludes B. Rust really can emit a preparation failure without a start record, so this is not an impossible event sequence.

**Fix:** recovery scope must include every requested depot not durably completed in this job, not merely depots with unmatched start records. Keep job scoping and identity checks.

**Acceptance:** combinations of preparation failure, transfer failure, cancellation, and completed siblings never silently reduce the requested install to a successful subset.

Sources: [`omega_resume.py:187`](../omega_resume.py#L187), [`omega_resume.py:510`](../omega_resume.py#L510), [`engine.rs:919`](src/engine.rs#L919).

### 3. Resume's execution subset overwrites complete installation intent

**Reproduced / Python boundary, including a real temporary tracking-file write.**

For a job where A completed and B did not, resume correctly selects only B for execution. But the rebuilt payload also contains only B in the manifest map and selected depot list. Shared finalization treats that list as the **entire desired installation**: `_save_main_depot_info()` removes existing entries outside it.

Probe result:

```text
before: 1: 100\n2: 199\n
resume selection: ['2']; manifests: {'2': '200'}
after: 2: 200\n
```

A's content can still exist while ASSella forgets its tracking record. Installation metadata likewise receives the reduced selection. Original build/branch/pin/DLC intent is also not present in the reconstructed payload; exact consequences depend on surviving installed metadata/settings and were not GUI-tested.

**Fix:** separate **installation intent** from **execution/recovery scope**. Persist complete desired depot/manifest/build/branch/pin/DLC context without storing secrets. Execute B; finalize A+B. Preserve existing no-ACF and DLC-only invariants.

**Acceptance:** resuming one failed depot preserves all intended installed depots and correct build/pin metadata, without restoring genuinely deselected depots.

Sources: [`omega_resume.py:510`](../omega_resume.py#L510), [`task_manager.py:1588`](../../managers/task_manager.py#L1588), [`post_install.py:286`](../../managers/finalize/post_install.py#L286), [`post_install.py:867`](../../managers/finalize/post_install.py#L867), [`assella_metadata.py:43`](../../utils/assella_metadata.py#L43).

### 4. `resume -validate` silently ignores the validation request

**Reproduced / bundled worker.**

Installed a valid file, then changed its contents while preserving size and mtime. Against the same saved request:

| Command | Exit | Corruption |
|---|---:|---|
| `resume ... -validate` | 0 | Remained untouched |
| Ordinary download with `-validate` | 0 | Repaired correctly |

The parser accepts the option, but `cmd_resume()` restores the saved `verify=false` and never applies the override. Several other accepted download flags are similarly not meaningful resume overrides.

**Fix:** explicitly define supported resume overrides, with supplied-vs-default provenance. Apply validation when requested, or reject unsupported combinations rather than ignoring them. A default parser value must not unintentionally replace a saved setting.

**Acceptance:** same-size/same-mtime corruption is detected/repaired by `resume -validate`, including after a completed file was journaled. Unsupported resume flags produce an actionable error.

Sources: [`main.rs:144`](src/main.rs#L144), [`main.rs:653`](src/main.rs#L653), [`jobspec.rs:140`](src/jobspec.rs#L140), [`engine.rs:1465`](src/engine.rs#L1465).

### 5. Non-atomic moved-chunk reuse corrupts its own sources and deletes the destination

**Reproduced / bundled worker; default atomic mode passed the same fixture.**

Update a two-chunk file from `[A, B]` to `[B, A]`:

- Default atomic replacement: succeeds, correct output.
- `-non-atomic`: exit 2, assembled SHA-1 failure, destination no longer exists.

The reuse copy loop reads/writes the same inode without a dependency-safe strategy. Writing B over A destroys the source needed for the later copy. The final mismatch path then unlinks `output_path`, which in non-atomic mode is the installed destination, not disposable staging.

This is deterministic data loss without a crash, not simply the documented crash-safety tradeoff of non-atomic writes.

**Fix:** either reject/disable this mode until safe, or make overlapping reuse dependency-safe with bounded scratch storage, including cycles and truncation. Verification failure must not blindly delete a pre-existing destination as if it were staging.

**Acceptance:** chunk swaps, shifts, cycles, size shrink/growth, bad edge data, cancellation, and final SHA failure have explicit safe outcomes. Keep atomic mode as the default; do not use non-atomic mode as a performance shortcut.

Sources: [`engine.rs:2038`](src/engine.rs#L2038), [`engine.rs:2087`](src/engine.rs#L2087), [`engine.rs:2300`](src/engine.rs#L2300), [`planner.rs:401`](src/planner.rs#L401).

### 6. A terminal bookkeeping error has no job-level recovery representation

**Reproduced / bundled worker.**

Made `.omega` unwritable after transfer began. Content and per-depot finalization completed, but final bookkeeping failed:

```text
exit: 1
installed content: correct
saved job status: running
incomplete command: []
```

This does **not** mean the repaired per-depot commit ordering regressed: every depot can legitimately be durably complete. The gap is that job-level compaction/spec-persistence failure is fatal to execution but invisible to depot-only discovery; Python similarly suppresses the all-depots-completed case.

**Fix:** distinguish content completion, required installation finalization, and optional housekeeping. If bookkeeping is required, give it a discoverable retry/reconcile state. If optional, emit a warning instead of an unrecoverable-looking failed job. Do not re-download committed content merely to repair job status.

**Acceptance:** permission failures and interruption between depot completion, job completion, compaction, and spec save produce a coherent status/recovery path.

Sources: [`engine.rs:1230`](src/engine.rs#L1230), [`jobspec.rs:224`](src/jobspec.rs#L224), [`omega_resume.py:314`](../omega_resume.py#L314).

## Priority 2 — anonymous authentication and transport resilience

### 7. LAN-cache routing is not equivalent to ordinary directory routing

**Source-confirmed. Relevant to ASSella's default LAN-cache setting.**

Three separate gaps share this boundary:

1. No detected cache falls back to public directory servers, but automatic anonymous-broker creation still checks the original `ServerSource::Directory`. A job originally marked `Lancache` gets no automatic broker. Token-required public hosts can therefore fail where ordinary directory mode could authenticate.
2. A successfully detected but broken cache becomes the only server. There is no bounded public-CDN fallback after its transfer attempts fail. The legacy Python path explicitly retries without `-use-lancache`.
3. `Lancache` does not carry the selected cell; no-cache directory fallback hardcodes cell 0.

No assertion is made that today's selected live CDN hosts require tokens or that brief cache faults defeat the existing retries.

**Fix:** retain effective routing state and configured region; provide a bounded cache-to-public transition, including the appropriate lazy broker. Preserve the no-local-probe rule under a proxy and any explicit network/privacy policy.

**Acceptance:** no cache + token-required public fixture; detected unavailable cache + healthy public fixture; selected nonzero cell retained; proxied jobs never perform local cache discovery.

Sources: [`engine.rs:396`](src/engine.rs#L396), [`engine.rs:498`](src/engine.rs#L498), [`main.rs:510`](src/main.rs#L510), [`download_depots_task.py:276`](../tasks/download_depots_task.py#L276), [`omega_download_task.py:473`](../tasks/omega_download_task.py#L473).

### 8. Temporary CM failures become permanent-looking authorization failures

**Reproduced / public Rust fetcher API; broader service-code classification source-confirmed.**

With one loopback CDN returning 403 and a broker that fails once with a temporary CM error, then would return a token:

```text
first fetch: AuthRequired("all CDN servers require an auth token ...")
immediate second fetch: same result
broker calls: 1
CDN requests: 1
original temporary error: absent from returned diagnostic
```

The fetcher handles only `Ok(Some(token))`; broker errors/timeouts fall through to host auth exclusion. Separately, the built-in broker treats every `ServiceMethodFailed` as a clean negative answer, including service results such as Busy, Timeout, ServiceUnavailable, and NotLoggedOn. The auth TTL does not rescue a chunk already failed terminally.

**Fix:** typed token outcomes: granted, definitive negative, transient service/transport failure, invalid session. Use bounded retry/reconnect with backoff and cancellation; retain sanitized diagnostics. Do not misreport an outage as a bad key or permanent denial.

**Acceptance:** transient error then successful token; temporary service results; session loss; broker timeout; genuine negative; cancellation; many concurrent requests do not create a login storm.

Sources: [`fetcher.rs:1208`](src/fetcher.rs#L1208), [`fetcher.rs:1281`](src/fetcher.rs#L1281), [`session.rs:577`](src/session.rs#L577), [`engine.rs:745`](src/engine.rs#L745). Dependency evidence: `steamroom 0.3.0`, `src/client/mod.rs:1013`, `src/enums/mod.rs:74`.

### 9. Rejected cached tokens and alternative CM endpoints lack recovery paths

**Source-confirmed; live incidence unmeasured.**

- The broker returns an unexpired cached token, but `TokenBroker` has no invalidation/force-refresh operation. After early CDN rejection, the fetcher can obtain and retry the same rejected token, then block the host. Ordinary token expiry is already handled; early rejection is the missing case.
- Proxied CM discovery picks the first parsable WebSocket endpoint and attempts only it. The direct dependency similarly tries the first endpoint of each protocol, not all returned endpoints.

**Fix:** rejection-driven bounded token refresh with single-flight coordination; rotate a bounded set of CM endpoints inside the existing total login budget. Keep every attempt inside the selected proxy route.

**Acceptance:** token A rejected before advertised expiry, replacement B accepted; endpoint A unavailable, B healthy; simultaneous rejection does not amplify RPCs; cancellation remains prompt.

Sources: [`session.rs:443`](src/session.rs#L443), [`session.rs:506`](src/session.rs#L506), [`session.rs:543`](src/session.rs#L543), [`fetcher.rs:1281`](src/fetcher.rs#L1281). Direct dependency: `steamroom-client 0.3.0`, `src/login/mod.rs:146`.

### 10. The CDN client and CM tunnel disagree about accepted proxy URLs

**Reproduced / public Rust APIs for a trailing slash; HTTPS capability source-confirmed.**

`build_client(Some("http://127.0.0.1:9/"))` accepts the configuration; CM tunneling rejects it during parsing with `bad proxy port`. No connection is needed to reproduce that disagreement. The hand-written parser interprets the slash as part of the port. HTTPS proxy URLs are accepted by the HTTP client but explicitly unsupported by CM tunneling.

**Fix:** share a standards-based URL representation, validate required proxy capabilities before work starts, and give a precise unsupported-capability error. Supporting HTTPS CONNECT tunnels is a separate scope choice; silently failing only when authentication becomes necessary is not.

Sources: [`fetcher.rs:710`](src/fetcher.rs#L710), [`session.rs:102`](src/session.rs#L102).

## Priority 2 — trustworthy progress, validation UX, and useful performance gains

### 11. Wire progress remains stale during a partial chunk; verification bytes can be fictitious

**Reproduced / bundled worker.**

Served half of a valid roughly 4 MiB encrypted chunk, then held the rest for one second:

```text
body bytes already sent: 2,097,168
reported wire bytes during hold: 0
reported verified bytes before any destination existed: 4,194,304
final reported verified bytes for the 4,194,304-byte fresh file: 8,388,608
```

Internal wire bytes are correctly counted at receive time, but public progress is emitted around planning/chunk completion, not on a periodic receive-time snapshot. A GUI heartbeat can show liveness, not the missing current wire count.

Verification accounting sets `hashed_for_verify` from the presence of an expected SHA, even when the file did not exist and no local verification read happened. Two genuine passes could legitimately exceed file size because this field measures hashing work; the reproduced fresh-file extra pass is not genuine work.

**Fix:** periodic bounded-rate progress snapshots while work is active; report actual read/hash work, not expected file length merely because a hash was available. Keep received bytes, assembled bytes, reused bytes, hash-work bytes, and durably committed content distinct.

**Acceptance:** partial/stalled/throttled chunks, failed responses, hedge losers, local-only verification, and missing files all produce honest counters without signal floods.

Sources: [`fetcher.rs:994`](src/fetcher.rs#L994), [`engine.rs:225`](src/engine.rs#L225), [`engine.rs:1969`](src/engine.rs#L1969), [`engine.rs:2002`](src/engine.rs#L2002), [`engine.rs:2256`](src/engine.rs#L2256).

### 12. Aggregate progress can stick at 100%; ETA ignores large reuse savings

**Reproduced / Python event-consumer boundary, not a live scheduling trace.**

The existing adapter given this legal event ordering:

```text
A starts with total 100; A reaches 100
B starts with total 900; B reaches 450
```

emits only `100%`. The denominator grows when late depot-start events arrive, but monotonic output prevents correction to 10% or 55%. Concurrent depot tasks announce their own totals after local preparation, so the ordering is possible. Existing tests announce both totals first.

Separately, ETA uses `max(manifest compressed total, planned fetch bytes)`. A synthetic 1,000 MiB total with 900 MiB reused, 100 MiB to fetch, and 20 MiB fetched still estimates against 980 MiB remaining rather than 80 MiB: a **12.25× denominator error** in that fixture.

Failed/duplicate transfers are included in wire totals, so simply subtracting total received bytes from a fixed successful-payload estimate is also not a reliable remaining-work model. `FilePlan` sums are not guaranteed exact wire totals when deduplication/retries/hedging occur.

**Fix:** establish all selected depot totals before determinate aggregate progress, e.g. a job-planned event. Track pending unique fetch work separately from total received traffic. Show preparing/verifying/downloading/committing/finalizing phases; whole-job 100% should require successful finalization, not just assembly of currently known content.

Sources: [`omega_download_task.py:796`](../tasks/omega_download_task.py#L796), [`omega_download_task.py:815`](../tasks/omega_download_task.py#L815), [`omega_download_task.py:861`](../tasks/omega_download_task.py#L861), [`engine.rs:1079`](src/engine.rs#L1079), [`engine.rs:1376`](src/engine.rs#L1376).

### 13. The GUI can reject a zero-repair verify because it demands space for a full install

**Source-confirmed; shared legacy policy, not an Omega-only regression.**

Before launching the worker, both wrappers require free space of roughly `1.2 * sum(depot_sizes)`, including verify jobs. Those sizes are full depot metadata, not the repair/reuse plan or necessarily the selected file subset. An intact 100 GiB installation with 20 GiB free can therefore be refused before a verify that needs no content staging/download at all.

**Fix:** distinguish full-install estimates from verification/repair and selective-update space requirements. Permit read-only checking first, then budget actual atomic repair staging before mutation. Do not assume a tiny network delta means tiny scratch usage: repairing a large archive atomically may require staging its full replacement.

**Acceptance:** intact low-free-space verify succeeds; actual insufficient repair space fails before destructive work; filtered and reused jobs are not charged the full depot; disk exhaustion still preserves default atomic guarantees.

Sources: [`omega_download_task.py:437`](../tasks/omega_download_task.py#L437), [`download_depots_task.py:220`](../tasks/download_depots_task.py#L220), [`download_depots_task.py:1740`](../tasks/download_depots_task.py#L1740).

### 14. Learned concurrency is incorrectly treated as the maximum

**Source-confirmed; throughput impact unmeasured.**

Shared preparation distinguishes the user's cap from the learned starting value. The latter becomes `-max-downloads`. Omega adds `-auto-downloads`, then Rust interprets the same number as the AIMD maximum. With cap 32 and learned start 8, the actual range is 2–8, not up to 32. Supplying 1 produces a maximum of 2.

**Fix:** separate start, minimum, and hard maximum through the prepared request and worker protocol. Use one clearly defined runtime controller rather than accidentally composing incompatible meanings.

**Acceptance:** cap 32/start 8 can adapt above 8 but never above 32; a hard cap of 1 is respected; manual mode remains exact. Benchmark before claiming faster throughput.

Sources: [`download_depots_task.py:1424`](../tasks/download_depots_task.py#L1424), [`omega_download_task.py:661`](../tasks/omega_download_task.py#L661), [`main.rs:529`](src/main.rs#L529), [`engine.rs:524`](src/engine.rs#L524).

### 15. Selective regex matching has a verified legacy compatibility regression

**Reproduced / bundled worker; legacy behavior checked in the shipped DLL's decompilation.**

Manifest entry `Data/Example.TXT`, filelist `regex:^data/.*\.txt$`: Omega exits 0 without installing the file. Its regex constructor is case-sensitive; legacy constructs filelist regexes with `.NET RegexOptions.IgnoreCase`.

Literal paths already have case-insensitive/separator-normalized handling. This is specifically a regex mismatch, not an absent filelist feature. Rust and .NET regex syntax also differ; arbitrary syntax parity should not be claimed.

**Fix:** preserve legacy case semantics for supported patterns and document/reject unsupported syntax clearly. Include selected-file counts in planning so an unexpectedly empty selection is visible rather than looking like a successful download of intended content.

Sources: [`filter.rs:17`](src/filter.rs#L17); decompiled legacy `Program`, filelist processing around lines 80–110.

### 16. Local windows are not a whole-job memory/descriptor budget

**Source-confirmed architecture limitation; no OOM or descriptor-exhaustion reproduction claimed.**

There is already a global network concurrency gate and a global CPU semaphore. Dedup retention is already capped at 32 entries / 32 MiB. Those protections are real.

However, each depot has up to 32 active files, and each file can schedule up to 48 chunk futures. Raw responses can outlive their network permit while waiting for CPU/decode/write work. The number of scheduled chunk futures can reach `32 * 48 * active_depots`; this is a scheduling bound, not a measured resident-buffer count. Reuse sources are likewise capped per file, not across the job.

**Fix:** job-global active-file, open-source/descriptor, and buffered-byte budgets. Hold byte reservations through receive/decode/write ownership, including dedup consumers and cancellation. Do not acquire a large buffer first and only then wait for the budget. Add cooperative cancellation checks inside long hash/copy loops; bounding blocking-task concurrency alone does not interrupt an already-running operation.

**Acceptance:** slow CPU/writer plus fast loopback delivery and multiple depots stays within a configured measured RSS envelope; low descriptor limits cause controlled backpressure; cancellation during a large local hash/copy has a bounded response. Preserve enough pipelining to avoid throughput collapse.

Sources: [`engine.rs:56`](src/engine.rs#L56), [`engine.rs:747`](src/engine.rs#L747), [`engine.rs:1076`](src/engine.rs#L1076), [`engine.rs:1519`](src/engine.rs#L1519), [`engine.rs:2193`](src/engine.rs#L2193), [`planner.rs:18`](src/planner.rs#L18), [`planner.rs:401`](src/planner.rs#L401), [`planner.rs:579`](src/planner.rs#L579).

## Shared workshop integration defects

These are **source-confirmed**, affect legacy as well as Omega, and are not evidence that Omega lacks workshop routing.

### 17. Batch success, per-item registration, and Pause disagree with actual execution

- Manifest/key/worker failures log and `continue`; normal loop exit emits 100% and completion. With Steam integration disabled, an all-failed batch can become successful history because no aggregate failure is propagated.
- Steam integration is outside the item loop. Two successful items register only the last. A successful A followed by B's manifest failure can combine B's `wid` with A's app/manifest/output-directory locals. A failed last worker can also reach post-loop registration. An all-preparation-failed batch with integration enabled can instead encounter uninitialized locals; not every failure sequence has the same outcome.
- The manager exposes Pause for workshop jobs, but `toggle_pause()` only dispatches to `download_task`; a clean workshop job uses `workshop_task`.

**Fix:** explicit per-item outcome records and aggregate success/partial-failure semantics; register each successful item exactly once from its own record; route controls to the active task, or hide unsupported controls. A child failure must not become an unqualified successful install/history entry.

**Acceptance:** two successes; success then manifest failure; last child failure; all failures; cancellation; Pause/Resume during an actual workshop transfer; registration calls match successful item identities exactly.

Sources: [`download_workshop_task.py:449`](../tasks/download_workshop_task.py#L449), [`download_workshop_task.py:640`](../tasks/download_workshop_task.py#L640), [`download_workshop_task.py:687`](../tasks/download_workshop_task.py#L687), [`download_workshop_task.py:703`](../tasks/download_workshop_task.py#L703), [`task_manager.py:1510`](../../managers/task_manager.py#L1510), [`task_manager.py:2199`](../../managers/task_manager.py#L2199), [`task_manager.py:2416`](../../managers/task_manager.py#L2416).

## A small number of high-value interface changes

These are proposed remedies tied to the findings, not a recommendation for a general rewrite.

1. **Shared prepared request plus durable installation intent.** Preparation should return structured depots/manifests, full desired selection, execution subset, resolved build/branch/pin/DLC context, file selection, transport requirement, region, and distinct concurrency start/cap. Each engine builds its own invocation from that representation. Today Omega reverse-parses DDM argv, and resume reconstructs a lossy approximation. Keep runtime keys/proxy credentials out of persisted intent.
2. **Versioned worker capabilities and typed outcomes.** Check the bundled worker's protocol/features before running a job. Use structured error categories for auth, temporary transport, proxy failure, storage, invalid input, install-busy, and required finalization. Python should not have to infer safe retry/rotation policy from error-text substrings. Add request IDs/control acknowledgements if the GUI promises applied pause/limit changes.
3. **One coherent job lifecycle and progress model.** Planning establishes complete denominators; execution reports separate network/local/commit work; finalization determines success. Discovery and finalizers consume the same intended scope and terminal-state semantics.

Do not discard the lease, pinned filesystem capabilities, durable ownership, private state modes, conservative legacy recovery, or per-file atomic replacement to simplify these changes.

## What would establish “as fast or faster” honestly

Historical [`SPIKE.md`](SPIKE.md) includes small Spacewar comparisons and sequential larger examples. It explicitly warns that tiny-depot gains are dominated by startup/login/cache latency. Those readings are historical evidence, not new benchmark results from this audit and not proof of sustained bulk superiority.

Use the shipped legacy DLL and the exact bundled Omega binary in alternating runs, not “all old then all new.” Record cold and warm cache conditions separately. At minimum:

- Fresh large depot, including many-small-file and large-archive workloads.
- Unchanged ordinary rerun versus true full verification; do not equate stat-hint skipping with a SHA verification pass.
- Same-size corruption and sparse repairs, moved-chunk updates, partial resume.
- Multiple depots, overlapping files, duplicate chunks.
- Slow disk/SD card, fast LAN, throttled WAN, CPU-limited decompression.
- Cache unavailable, token-required CDN, temporary CM failure, proxy replacement, packet stalls, corrupt edge responses.

Measure wall time, **actual received bytes**, successful useful bytes, retries/duplicate traffic, peak RSS, peak descriptors, CPU time, disk reads/writes, cancellation latency, and GUI status accuracy. Verify output hashes and installed metadata after every run. Use multiple repetitions/distributions, not one best result.

Live tests still needed: real anonymous token issuance **and a successful authenticated transfer**, including proxy routing; real workshop registration; branch/pin/DLC finalization; ARM64 packaged GUI execution. Current ignored broker tests accept `Ok(None)`, so passing them alone does not establish token issuance. A zero chunk counter does not prove absence of directory/CM/network requests.

## Suggested implementation order and release gates

1. **Recovery/privacy/state first:** findings 1–6. Add failing regressions before changes. Until fixed, keep default atomic mode and do not advertise seamless restart/verify parity.
2. **Make anonymous routing/recovery robust:** findings 7–10, with hermetic broker/directory/cache/proxy fault injection; then explicitly scoped live validation.
3. **Make the GUI truthful and effective:** findings 11–15 and workshop outcomes/controls. Test late event ordering, reuse-heavy ETA, low-space verification, complete selection preservation, and failure history.
4. **Establish resource envelopes and performance:** finding 16; systematic kill/fault tests around promotion, metadata/pruning, completion/compaction, and ASSella finalization; parser/property/fuzz testing; interleaved large-depot benchmarks.

Release success means both correct files and correct ASSella state: no silent direct fallback, omitted required depot, false success, wrong workshop registration, or misleading final completion. Feature count and passing existing suites are insufficient substitutes.

## Session evidence artifacts

Temporary files retained on the audit machine, not committed fixtures:

- `/tmp/omega_parity_probes.py`, `/tmp/omega-parity-probe-results.json`: bundled-worker reproductions. Uses synthetic fixture helpers in `/tmp/omega_battle_review.py`.
- `/tmp/omega_integration_confirm.py`, `/tmp/omega-integration-confirm-results.json`: independently reproduced Python recovery/finalization/argv/progress/ETA behavior without importing the application.
- `/tmp/omega-auth-confirm/`, `/tmp/omega-auth-confirm-results.json`: public Rust API transient-broker and proxy-parser probes, using only loopback traffic.
- `/tmp/omega-integration-audit.md`, `/tmp/omega-session-audit.md`: delegated read-only source investigations, checked against the primary sources for the findings above.
- `/tmp/omega-ddm-artifact.json`, `/tmp/omega-ddm-members.json`, `/tmp/omega-ddm-decompiled/`: shipped-assembly metadata/decompilation evidence.

These are investigation aids, not a new maintained regression suite. The acceptance cases above should become repository tests when fixes are implemented.
