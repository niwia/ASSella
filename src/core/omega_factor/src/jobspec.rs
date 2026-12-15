//! Persisted job specification (`.omega/job.json`) + incomplete-job scan.
//!
//! The journal records what *happened*; the job spec records what was
//! *requested*, so a job can be resumed after the embedding application
//! (ASSella) closes — respawn the worker with the same spec and it picks
//! up from journal/staging state. Secrets policy:
//! - Depot keys are **not** persisted by default: the spec stores a SHA-1
//!   fingerprint per depot instead (`key_fingerprints`), and resume must
//!   re-supply keys (verified against the fingerprint). Set
//!   `JobRequest::persist_keys` to store keys inline (same trust level as
//!   the output directory itself).
//! - The initial speed cap (`speed_limit_bps`, 0 = unlimited) is a plain
//!   request setting, not a secret: it persists verbatim so a resume
//!   re-applies the saved cap from its first byte unless an explicit
//!   resume override replaces it (explicit 0 clears it). Specs predating
//!   the field load it as the serde default 0.
//! - Proxy URLs are never persisted (they may embed credentials); resume
//!   re-supplies `-proxy` explicitly. `proxy_present` remembers that one
//!   was in effect for a single attempt, while `proxy_required` is the
//!   sticky requirement (from the attempt, the saved spec, or the install
//!   intent): an explicit direct-resume consent applies per attempt only
//!   and never downgrades it.
//! - The caller's full-installation *intent* (see [`InstallIntent`]) is
//!   staged outside the install, validated against a strict allowlist (no
//!   keys, tokens, proxy URLs, or consent), then persisted by the worker
//!   under the install lease to `.omega/install-intent.json` (0600 atomic)
//!   and bound into the spec by `intent_id` + the worker-generated
//!   `job_id` before any content work. Specs predating intent support
//!   simply carry `install_intent: None` and remain usable conservatively.

use std::collections::{HashMap, HashSet};
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};

use crate::engine::{DepotSpec, JobRequest, ServerSource, NON_ATOMIC_REJECTED};
use crate::error::{OmegaError, Result};

pub const JOB_SPEC_SCHEMA: u32 = 1;

/// Schema of the staged/persisted install intent (mirrors ASSella's
/// `omega_resume._INTENT_SCHEMA`-sanitized allowlist, plus the caller's
/// `intent_id` binding; the worker-generated execution `job_id` lives in
/// the job spec, never in the intent).
pub const INSTALL_INTENT_SCHEMA: u32 = 1;
/// Intent filename under the pinned `.omega` directory.
pub const INSTALL_INTENT_FILENAME: &str = "install-intent.json";
/// Python finalization acknowledgement filename under `.omega` (written
/// by the worker's `ack-finalized` command under the install lease).
pub const FINALIZATION_ACK_FILENAME: &str = "finalization-done.json";
/// Upper bound for a staged intent file read from outside the install.
const MAX_STAGED_INTENT_BYTES: u64 = 256 * 1024;

/// Lexically absolutize a path (resolving `.`/`..` without touching the
/// filesystem), for containment/equality checks on possibly-not-yet-created
/// paths (staged intent outside the install, intent `installdir` match).
pub fn absolute_lexical_path(path: &Path) -> PathBuf {
    use std::path::Component;
    let mut out = if path.is_absolute() {
        PathBuf::new()
    } else {
        std::env::current_dir().unwrap_or_default()
    };
    for component in path.components() {
        match component {
            Component::RootDir => out = PathBuf::from("/"),
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(part) => out.push(part),
            Component::Prefix(prefix) => out.push(prefix.as_os_str()),
        }
    }
    out
}

fn intent_decimal_err(value: &str, what: &str) -> std::result::Result<(), String> {
    if value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
        return Err(format!(
            "install intent {what} must be a decimal number, got '{value}'"
        ));
    }
    Ok(())
}

fn intent_text_err(value: &str, what: &str, max: usize) -> std::result::Result<(), String> {
    if value.chars().count() > max || value.chars().any(|c| c.is_control()) {
        return Err(format!(
            "install intent {what} is too long or contains control characters"
        ));
    }
    Ok(())
}

/// The caller's durable whole-installation intent, staged outside the
/// install and persisted by the worker under `.omega/install-intent.json`.
/// Strict allowlist (`deny_unknown_fields`): depot keys, tokens, proxy
/// URLs, and direct-resume consent have no representation here and any
/// smuggled field rejects the whole intent. Field types mirror ASSella's
/// sanitized intent exactly (string app/depot/manifest/build IDs).
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InstallIntent {
    /// Caller-generated binding for this logical installation attempt
    /// (e.g. ASSella's intent UUID); the worker never invents or changes it.
    pub intent_id: String,
    /// Worker job that bound this intent when persisted by Rust. A staged
    /// file may carry `null`/absent (fresh) or the previous attempt's id
    /// (restaged resume); it is **never trusted** — the worker always
    /// overwrites it with the current generated job_id on bind.
    #[serde(default)]
    pub worker_job_id: Option<String>,
    pub schema_version: u32,
    pub appid: String,
    pub game_name: String,
    pub installdir: String,
    pub desired_depot_ids: Vec<String>,
    pub manifests: HashMap<String, String>,
    pub buildid: String,
    pub branch: String,
    pub pin_build: Option<bool>,
    pub is_rollback: bool,
    pub is_bundle_stale: bool,
    pub is_dlc_only: bool,
    pub selected_dlcs: Vec<String>,
    pub selected_files: Vec<String>,
    pub proxy_required: bool,
    pub is_standalone: bool,
}

pub(crate) fn normalize_filelist_entry(raw: &str) -> std::result::Result<Option<String>, String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return Ok(None);
    }
    if let Some(pattern) = trimmed.strip_prefix("regex:") {
        if pattern.is_empty() {
            return Err("empty regex: pattern in selective filelist".to_owned());
        }
        return Ok(Some(trimmed.to_owned()));
    }
    Ok(Some(trimmed.replace('\\', "/")))
}

impl InstallIntent {
    /// Validate an install intent payload loaded from JSON before applying it.
    /// Structural validation of a staged (or library-constructed) intent.
    pub fn validate(&self) -> std::result::Result<(), String> {
        if self.schema_version != INSTALL_INTENT_SCHEMA {
            return Err(format!(
                "unsupported install intent schema {} (expected {INSTALL_INTENT_SCHEMA})",
                self.schema_version
            ));
        }
        if self.intent_id.is_empty()
            || self.intent_id.chars().count() > 128
            || !self
                .intent_id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'_' || b == b'-')
        {
            return Err(
                "install intent intent_id must be 1..=128 chars of [A-Za-z0-9._-]".to_owned(),
            );
        }
        if let Some(worker_job_id) = &self.worker_job_id {
            // Staged values are advisory only (overwritten on bind); still
            // bound their shape so a smuggled oversized/control value fails.
            intent_text_err(worker_job_id, "worker_job_id", 128)?;
        }
        intent_decimal_err(&self.appid, "appid")?;
        self.appid
            .parse::<u32>()
            .map_err(|_| "install intent appid is out of range".to_owned())?;
        intent_text_err(&self.game_name, "game_name", 1024)?;
        intent_text_err(&self.installdir, "installdir", 1024)?;
        intent_text_err(&self.branch, "branch", 256)?;
        if !self.buildid.is_empty() {
            intent_decimal_err(&self.buildid, "buildid")?;
        }
        if self.desired_depot_ids.is_empty() || self.desired_depot_ids.len() > 1024 {
            return Err("install intent desired_depot_ids must be a non-empty list".to_owned());
        }
        let mut desired: HashSet<&str> = HashSet::new();
        for depot in &self.desired_depot_ids {
            intent_decimal_err(depot, "desired_depot_ids entry")?;
            depot
                .parse::<u32>()
                .map_err(|_| "install intent desired depot id out of range".to_owned())?;
            if !desired.insert(depot.as_str()) {
                return Err(format!(
                    "install intent desired_depot_ids contains duplicate '{depot}'"
                ));
            }
        }
        for (depot, gid) in &self.manifests {
            if !desired.contains(depot.as_str()) {
                return Err(format!(
                    "install intent manifests key '{depot}' is not in desired_depot_ids"
                ));
            }
            intent_decimal_err(gid, "manifests value")?;
            gid.parse::<u64>()
                .map_err(|_| "install intent manifest gid out of range".to_owned())?;
        }
        if self.selected_dlcs.len() > 4096 {
            return Err("install intent selected_dlcs is too large".to_owned());
        }
        for dlc in &self.selected_dlcs {
            intent_text_err(dlc, "selected_dlcs entry", 64)?;
            if dlc.is_empty() {
                return Err("install intent selected_dlcs entry must not be empty".to_owned());
            }
        }
        if self.selected_files.len() > 100_000 {
            return Err("install intent selected_files is too large".to_owned());
        }
        for file in &self.selected_files {
            if file.trim().starts_with("regex:") {
                crate::filter::FileFilter::from_filelist(&[file.trim().to_owned()])
                    .map_err(|e| format!("invalid install intent regex: {e}"))?;
            } else {
                crate::planner::sanitize_rel_path(file)
                    .map_err(|e| format!("install intent selected_files entry '{file}': {e}"))?;
            }
        }
        Ok(())
    }

    /// Cross-check the intent against the concrete job about to run: same
    /// app, same install dir (when the intent records one), and every
    /// requested depot/manifest/selective filter inside the desired
    /// installation scope. The intent may describe a *fuller* installation
    /// than this job's execution subset (completed siblings included) — that
    /// is expected on resumes/recovery and is the point of the binding.
    pub fn validate_against(&self, req: &JobRequest) -> std::result::Result<(), String> {
        let filelist_text = match (&req.filelist, !self.selected_files.is_empty()) {
            (Some(fl), true) => Some(std::fs::read_to_string(fl).map_err(|e| {
                format!(
                    "cannot read job filelist {} to verify against install intent: {e}",
                    fl.display()
                )
            })?),
            _ => None,
        };
        self.validate_against_filelist(req, filelist_text.as_deref())
    }

    pub(crate) fn validate_against_filelist(
        &self,
        req: &JobRequest,
        filelist_text: Option<&str>,
    ) -> std::result::Result<(), String> {
        self.validate()?;
        let appid: u32 = self
            .appid
            .parse()
            .map_err(|_| "install intent appid is out of range".to_owned())?;
        if appid != req.app_id {
            return Err(format!(
                "install intent appid {appid} does not match job app {}",
                req.app_id
            ));
        }
        if !self.installdir.is_empty() {
            // ASSella records either the concrete output path (absolute)
            // or the Steam install folder name (relative). Absolute values
            // must match the job directory lexically; a bare folder name
            // must at least name this directory.
            let intent_path = Path::new(&self.installdir);
            let matches = if intent_path.is_absolute() {
                absolute_lexical_path(intent_path) == absolute_lexical_path(&req.output_dir)
            } else {
                intent_path.file_name() == req.output_dir.file_name()
            };
            if !matches {
                return Err(format!(
                    "install intent installdir '{}' does not match job output directory '{}'",
                    self.installdir,
                    req.output_dir.display()
                ));
            }
        }
        // Selective-filter contract: an intent that records selected
        // files (literal, `regex:`, or mixed) must run with that exact
        // normalized filter — never unfiltered and never broadened.
        if !self.selected_files.is_empty() {
            let Some(text) = filelist_text else {
                return Err(
                    "install intent records a selective file filter but this job carries none; refusing to download unfiltered"
                        .to_owned(),
                );
            };
            let mut want = HashSet::with_capacity(self.selected_files.len());
            for entry in &self.selected_files {
                if let Some(norm) = normalize_filelist_entry(entry)? {
                    want.insert(norm);
                }
            }
            if want.is_empty() {
                return Err(
                    "install intent selective file list contains no active entries".to_owned(),
                );
            }
            let mut got = HashSet::new();
            for line in text.lines() {
                if let Some(norm) = normalize_filelist_entry(line)? {
                    got.insert(norm);
                }
            }
            if want != got {
                return Err(format!(
                    "job filelist does not match install intent selected_files (intent {} entries, filter {} entries); refusing to run a different selection",
                    want.len(),
                    got.len()
                ));
            }
        }
        for depot in &req.depots {
            let did = depot.depot_id.to_string();
            if !self.desired_depot_ids.iter().any(|d| d == &did) {
                return Err(format!(
                    "install intent does not include depot {} requested by this job",
                    depot.depot_id
                ));
            }
            if let Some(gid) = self.manifests.get(&did) {
                if gid != &depot.manifest_id.to_string() {
                    return Err(format!(
                        "install intent manifest for depot {} is {gid}, job requests {}",
                        depot.depot_id, depot.manifest_id
                    ));
                }
            }
        }
        Ok(())
    }
}

/// Read and validate a staged intent file from outside the install. The
/// path must be a private (0600-created by the caller), single-link,
/// non-symlink regular file — opened with the same no-follow private-state
/// rules as `.omega` state, size-capped, strict-allowlist parsed.
pub fn load_staged_intent_file(path: &Path) -> Result<InstallIntent> {
    use std::io::Read as _;
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    let mut file = crate::install_root::open_private(path, &mut options).map_err(|e| {
        OmegaError::Config(format!(
            "cannot read staged install intent {}: {e}",
            path.display()
        ))
    })?;
    let mut bytes = Vec::new();
    file.by_ref()
        .take(MAX_STAGED_INTENT_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| {
            OmegaError::Config(format!(
                "cannot read staged install intent {}: {e}",
                path.display()
            ))
        })?;
    if bytes.len() as u64 > MAX_STAGED_INTENT_BYTES {
        return Err(OmegaError::Config(format!(
            "staged install intent {} exceeds {} bytes",
            path.display(),
            MAX_STAGED_INTENT_BYTES
        )));
    }
    let intent: InstallIntent = serde_json::from_slice(&bytes).map_err(|e| {
        OmegaError::Config(format!(
            "invalid staged install intent {}: {e}",
            path.display()
        ))
    })?;
    intent.validate().map_err(OmegaError::Config)?;
    Ok(intent)
}

/// fsync a directory (by its pinned handle path, e.g. `InstallRoot`'s
/// `/proc/self/fd/N` omega directory) and propagate any failure. An ack
/// *visible* in that directory is only durable once the parent directory
/// entry itself is synced — file-content fsync alone (what `write_atomic`
/// already does for a fresh ack) does not cover an ack written by
/// another/earlier process whose directory entry was never synced. Every
/// path that *relies* on an existing ack (idempotent Ok in
/// [`ack_finalized`], already-finalized suppression in the engine) must
/// pass this sync first; a failure propagates as `io` and the valid ack
/// is left intact for a later retry — never unlinked on a transient
/// sync error.
pub(crate) fn fsync_pinned_dir(dir: &Path) -> io::Result<()> {
    std::fs::File::open(dir)?.sync_all()
}

/// Typed view of `.omega/finalization-done.json`
/// (`{intent_id, worker_job_id}`), written by [`ack_finalized`] under the
/// install lease. Fields are `Option` because acks predating intent
/// binding (or ack files carrying only one half of the pair) parse with
/// the missing half as `None` — exactly the `as_str()` semantics the
/// previous `serde_json::Value` call sites used — so pair comparisons
/// keep treating absent/non-string fields as "no binding".
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub(crate) struct FinalizationAck {
    #[serde(default)]
    pub intent_id: Option<String>,
    #[serde(default)]
    pub worker_job_id: Option<String>,
}

/// Outcome of reading a finalization ack, keeping the three failure
/// modes the call sites must treat differently explicit instead of
/// collapsing them into `Option`: a missing/unreadable ack falls
/// through (the previous `if let Ok(bytes)` behavior), while corrupt
/// JSON is a hard error at sites that rely on an existing ack.
pub(crate) enum AckRead {
    Missing,
    // Payload retained so callers can distinguish IO failures from a
    // missing ack; current call sites intentionally fall through on both.
    #[allow(dead_code)]
    Io(io::Error),
    Valid(FinalizationAck),
    InvalidJson(serde_json::Error),
}

impl FinalizationAck {
    /// Parse ack bytes. Parsing goes through `serde_json::Value` first
    /// so corrupt JSON surfaces the same `serde_json::Error` display the
    /// previous call sites reported, and non-string field values keep
    /// mapping to `None` via `as_str()` at every site.
    pub(crate) fn parse(bytes: &[u8]) -> AckRead {
        match serde_json::from_slice::<serde_json::Value>(bytes) {
            Ok(value) => AckRead::Valid(Self {
                intent_id: value
                    .get("intent_id")
                    .and_then(|v| v.as_str())
                    .map(str::to_owned),
                worker_job_id: value
                    .get("worker_job_id")
                    .and_then(|v| v.as_str())
                    .map(str::to_owned),
            }),
            Err(e) => AckRead::InvalidJson(e),
        }
    }

    fn read_with(omega_dir: &Path, read: fn(&Path) -> io::Result<Vec<u8>>) -> AckRead {
        match read(&omega_dir.join(FINALIZATION_ACK_FILENAME)) {
            Ok(bytes) => Self::parse(&bytes),
            Err(e) if e.kind() == io::ErrorKind::NotFound => AckRead::Missing,
            Err(e) => AckRead::Io(e),
        }
    }

    /// Read via the pinned private-state reader (symlink/link-safe,
    /// size-capped) used by sites holding the install lease.
    pub(crate) fn read_in(omega_dir: &Path) -> AckRead {
        Self::read_with(omega_dir, crate::install_root::read_private)
    }

    /// True when this ack binds exactly the spec's `(intent, job)` pair:
    /// the spec must carry a job id, the ack's worker job must equal it,
    /// and intent ids must match as options (both absent also matches,
    /// mirroring the engine's previous inline suppression check).
    pub(crate) fn matches_spec(&self, spec: &JobSpecFile) -> bool {
        let spec_job = spec.job_id.as_deref();
        let spec_intent = spec
            .install_intent
            .as_ref()
            .map(|intent| intent.intent_id.as_str());
        spec_job.is_some()
            && self.worker_job_id.as_deref() == spec_job
            && self.intent_id.as_deref() == spec_intent
    }

    pub(crate) fn matches_pair(&self, intent_id: &str, job_id: &str) -> bool {
        self.intent_id.as_deref() == Some(intent_id)
            && self.worker_job_id.as_deref() == Some(job_id)
    }
}

/// Record ASSella's finalization acknowledgement for one bound
/// (intent, worker job): writes `.omega/finalization-done.json`
/// (`{intent_id, worker_job_id}`, 0600 atomic + fsync via the private
/// writer) **while holding the install lease**, so Python can finalize
/// sidecars only after this durable ack and then clean them up safely
/// (no caller-side lock-file handling needed at consume time).
/// Idempotent for the same pair (the existing-ack branch requires a
/// successful parent-directory fsync before returning Ok — see
/// [`fsync_pinned_dir`]); a mismatched pair, a spec that does not
/// bind exactly this intent+job, a bound job without a durable
/// `depot_completed` for every requested depot+manifest in its journal
/// segment, or a conflicting existing ack is an error and writes nothing
/// (finalization can only be acked for content that actually completed).
/// A missing spec is refused before anything is created.
pub fn ack_finalized(output_dir: &Path, intent_id: &str, job_id: &str) -> Result<()> {
    if intent_id.is_empty() || job_id.is_empty() {
        return Err(OmegaError::Config(
            "finalization ack requires a non-empty intent id and job id".into(),
        ));
    }
    // Refuse before creating anything when there is no saved job to ack.
    load_job_spec(output_dir)?;
    let root = crate::install_root::InstallRoot::open(output_dir).map_err(OmegaError::Io)?;
    let spec = load_job_spec_in(root.omega())?;
    let bound_intent = spec.install_intent.as_ref().map(|i| i.intent_id.as_str());
    if spec.job_id.as_deref() != Some(job_id) || bound_intent != Some(intent_id) {
        return Err(OmegaError::Config(format!(
            "finalization ack mismatch: saved spec binds intent '{}' job '{}', ack requests intent '{intent_id}' job '{job_id}'",
            bound_intent.unwrap_or("<none>"),
            spec.job_id.as_deref().unwrap_or("<none>")
        )));
    }
    let ack_path = root.omega().join(FINALIZATION_ACK_FILENAME);
    match FinalizationAck::read_in(root.omega()) {
        AckRead::Valid(existing) => {
            if existing.matches_pair(intent_id, job_id) {
                // Idempotent, but only once the ack's directory entry is
                // proven durable: a merely-visible ack from another process
                // may not survive a crash. Sync failure propagates (the
                // valid ack is left untouched for retry — never unlinked).
                fsync_pinned_dir(root.omega()).map_err(OmegaError::Io)?;
                return Ok(());
            }
            return Err(OmegaError::Config(format!(
                "finalization ack conflict: {FINALIZATION_ACK_FILENAME} already acknowledges a different intent/job"
            )));
        }
        AckRead::InvalidJson(e) => {
            return Err(OmegaError::Config(format!(
                "invalid existing finalization ack: {e}"
            )));
        }
        // No readable ack yet: fall through to the durable-completion
        // check and the write below, as before.
        AckRead::Missing | AckRead::Io(_) => {}
    }
    // Content must actually be complete for this job: every requested
    // depot needs a durable completion for the exact manifest in this
    // job's journal segment. Acking a failed/incomplete job would let a
    // caller consume finalization state for content that never landed.
    let journal_path = root.omega().join("journal.log");
    let (records, _) = crate::journal::replay(&journal_path).unwrap_or_default();
    let segment = job_segment(&records, job_id);
    for depot in &spec.request.depots {
        let done = segment.iter().any(|rec| {
            rec.kind == "depot_completed"
                && rec.depot_id == Some(depot.depot_id)
                && rec.manifest_id == Some(depot.manifest_id)
        });
        if !done {
            return Err(OmegaError::Config(format!(
                "cannot ack finalization: depot {} manifest {} has no durable completion for job '{job_id}'",
                depot.depot_id, depot.manifest_id
            )));
        }
    }
    let ack = serde_json::json!({
        "intent_id": intent_id,
        "worker_job_id": job_id,
    });
    let bytes = serde_json::to_vec_pretty(&ack).map_err(io::Error::other)?;
    crate::depot_config::write_atomic(&ack_path, &bytes).map_err(OmegaError::Io)?;
    Ok(())
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PersistedRequest {
    pub app_id: u32,
    pub depots: Vec<DepotSpec>,
    pub output_dir: PathBuf,
    pub max_concurrency: usize,
    pub auto_concurrency: Option<(usize, usize)>,
    /// Initial global speed cap in bytes/sec (0 = unlimited). Plain
    /// request setting — deliberately not treated as a secret (unlike
    /// depot keys/proxy URLs above). Absent (serde default 0) in specs
    /// written before this field existed.
    #[serde(default)]
    pub speed_limit_bps: u64,
    pub verify: bool,
    pub non_atomic: bool,
    pub filelist: Option<PathBuf>,
    pub servers: ServerSource,
    /// Download region cell ID retained for `Lancache` fallback; defaults
    /// to 0 when loading older specs that predate this field.
    #[serde(default)]
    pub fallback_cell_id: u32,
    pub proxy_present: bool,
    /// Sticky "this job must not go direct" requirement: set when a proxy
    /// was used, the install intent requires one, or a prior spec recorded
    /// it. A per-attempt direct consent never clears it; `proxy_present`
    /// above only describes the *last* attempt. Absent (default false) in
    /// specs written before this field existed — effective requirement
    /// then falls back to `proxy_present`.
    #[serde(default)]
    pub proxy_required: bool,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct JobSpecFile {
    pub schema_version: u32,
    /// "running" | "completed" | "failed"
    pub status: String,
    pub saved_unix: u64,
    pub job_id: Option<String>,
    pub request: PersistedRequest,
    /// SHA-1 hex of each depot's key at save time (integrity check on resume).
    pub key_fingerprints: HashMap<u32, String>,
    /// The caller's whole-installation intent bound to this execution
    /// (`job_id` above is the worker-generated attempt id). `None` in specs
    /// written before intent support — those remain usable conservatively.
    #[serde(default)]
    pub install_intent: Option<InstallIntent>,
}

/// Clamp a saved/requested AIMD range to the job's concurrency ceiling:
/// the effective max never exceeds `max_concurrency` (floor 1, so the
/// cap=1 boundary stays exactly 1) and the min is clamped into
/// `1..=effective_max`. Applied both when persisting a request and when
/// restoring a saved spec, so legacy widened bounds (e.g. `(2, 2)` with
/// max 1) can never resurrect above the ceiling on resume.
fn normalize_auto_concurrency(
    range: Option<(usize, usize)>,
    max_concurrency: usize,
) -> Option<(usize, usize)> {
    let (min_n, max_n) = range?;
    let effective_max = max_n.min(max_concurrency.max(1)).max(1);
    let effective_min = min_n.clamp(1, effective_max);
    Some((effective_min, effective_max))
}

fn key_fingerprint(key_hex: &str) -> String {
    Sha1::digest(key_hex.trim().as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

impl JobSpecFile {
    pub fn from_request(
        req: &JobRequest,
        status: &str,
        job_id: Option<String>,
        persist_keys: bool,
    ) -> Self {
        let mut fingerprints = HashMap::new();
        let depots = req
            .depots
            .iter()
            .map(|d| {
                fingerprints.insert(d.depot_id, key_fingerprint(&d.key_hex));
                let mut d = d.clone();
                if !persist_keys {
                    d.key_hex = String::new();
                }
                d
            })
            .collect();
        Self {
            schema_version: JOB_SPEC_SCHEMA,
            status: status.to_owned(),
            saved_unix: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_secs())
                .unwrap_or(0),
            job_id,
            request: PersistedRequest {
                app_id: req.app_id,
                depots,
                output_dir: req.output_dir.clone(),
                max_concurrency: req.max_concurrency,
                auto_concurrency: normalize_auto_concurrency(
                    req.auto_concurrency,
                    req.max_concurrency,
                ),
                // Resolved effective cap (run_job writes the resolution
                // back into the request before any spec save); an
                // unresolved request persists the unlimited default.
                speed_limit_bps: req.speed_limit_bps.unwrap_or(0),
                verify: req.verify,
                non_atomic: req.non_atomic,
                filelist: req.filelist.clone(),
                servers: req.servers.clone(),
                fallback_cell_id: req.fallback_cell_id,
                proxy_present: req.proxy.is_some(),
                proxy_required: req.proxy_required
                    || req.proxy.is_some()
                    || req
                        .install_intent
                        .as_ref()
                        .is_some_and(|intent| intent.proxy_required),
            },
            key_fingerprints: fingerprints,
            install_intent: req.install_intent.clone(),
        }
    }

    /// Rebuild a runnable request, filling depot keys from `keys` when the
    /// persisted spec did not store them. Fingerprints are verified when a
    /// key is supplied for a depot that has one recorded.
    pub fn into_request(
        self,
        keys: &HashMap<u32, String>,
        proxy: Option<String>,
    ) -> Result<JobRequest> {
        self.into_request_with_direct_resume(keys, proxy, false)
    }

    /// Like [`Self::into_request`], with an explicit per-attempt
    /// direct-resume consent. Consent lets *this* attempt run without a
    /// proxy, but the sticky `proxy_required` requirement (saved spec or
    /// install intent) is carried into the restored request untouched, so
    /// the next attempt must consent (or proxy) again — consent is never
    /// persisted as a downgrade.
    pub fn into_request_with_direct_resume(
        self,
        keys: &HashMap<u32, String>,
        proxy: Option<String>,
        allow_direct_resume: bool,
    ) -> Result<JobRequest> {
        // A restored non-atomic request can never become runnable: reject
        // at conversion time (before keys, install lease, or network) so
        // every resume path fails loudly instead of executing the unsafe
        // same-inode reuse path. `run_job` re-enforces this for direct
        // library callers.
        if self.request.non_atomic {
            return Err(OmegaError::Config(NON_ATOMIC_REJECTED.to_owned()));
        }
        let proxy_required = self.request.proxy_required
            || self.request.proxy_present
            || self
                .install_intent
                .as_ref()
                .is_some_and(|intent| intent.proxy_required);
        if proxy_required && proxy.is_none() && !allow_direct_resume {
            return Err(OmegaError::Config(
                "interrupted job requires a proxy; explicit consent is required to resume direct"
                    .into(),
            ));
        }
        let mut depots = self.request.depots.clone();
        for depot in &mut depots {
            if depot.key_hex.is_empty() {
                let Some(k) = keys.get(&depot.depot_id) else {
                    return Err(OmegaError::Config(format!(
                        "no depot key supplied to resume depot {} (pass -depotkeys)",
                        depot.depot_id
                    )));
                };
                depot.key_hex = k.clone();
            }
            if let Some(fp) = self.key_fingerprints.get(&depot.depot_id) {
                if &key_fingerprint(&depot.key_hex) != fp {
                    return Err(OmegaError::Config(format!(
                        "supplied key for depot {} does not match the interrupted job's key fingerprint",
                        depot.depot_id
                    )));
                }
            }
        }
        let mut req = JobRequest::new(self.request.app_id, self.request.output_dir.clone());
        req.depots = depots;
        req.max_concurrency = self.request.max_concurrency;
        // Normalize saved AIMD bounds against the saved concurrency
        // ceiling: legacy specs written with a widened ceiling (e.g.
        // auto (2, 2) alongside max_concurrency 1) must never restore
        // as a live range above the saved max.
        req.auto_concurrency =
            normalize_auto_concurrency(self.request.auto_concurrency, self.request.max_concurrency);
        // The saved cap is an explicit persisted value (0 = unlimited):
        // restore it as an explicit override, never as "unspecified".
        req.speed_limit_bps = Some(self.request.speed_limit_bps);
        req.verify = self.request.verify;
        req.non_atomic = self.request.non_atomic;
        req.filelist = self.request.filelist.clone();
        req.servers = self.request.servers.clone();
        req.fallback_cell_id = self.request.fallback_cell_id;
        req.persist_keys = self.request.depots.iter().any(|d| !d.key_hex.is_empty());
        req.proxy = proxy;
        req.proxy_required = proxy_required;
        req.allow_direct_resume = allow_direct_resume;
        req.install_intent = self.install_intent.clone();
        Ok(req)
    }
}

pub fn spec_path(output_dir: &Path) -> PathBuf {
    output_dir.join(".omega").join("job.json")
}

/// Atomically persist the spec (tmp + rename in the same directory).
pub fn save_job_spec(
    output_dir: &Path,
    req: &JobRequest,
    status: &str,
    job_id: Option<String>,
) -> io::Result<()> {
    let omega_dir = output_dir.join(".omega");
    std::fs::create_dir_all(&omega_dir)?;
    save_job_spec_in(&omega_dir, req, status, job_id)
}

pub(crate) fn save_job_spec_in(
    omega_dir: &Path,
    req: &JobRequest,
    status: &str,
    job_id: Option<String>,
) -> io::Result<()> {
    save_job_spec_in_with_filelist(omega_dir, req, status, job_id, None)
}

pub(crate) fn save_job_spec_in_with_filelist(
    omega_dir: &Path,
    req: &JobRequest,
    status: &str,
    job_id: Option<String>,
    filelist_snapshot: Option<&[u8]>,
) -> io::Result<()> {
    let path = omega_dir.join("job.json");
    // Snapshot the previous spec before anything is overwritten: loose
    // sidecar retirement (below) is exact-ownership based on the binding
    // this save supersedes.
    let previous_spec = load_job_spec_in(omega_dir).ok();
    let mut spec = JobSpecFile::from_request(req, status, job_id, req.persist_keys);
    // Snapshot external (often /tmp) selective filelists inside `.omega/filelist.txt`
    // so ASSella's post-exit temp cleanup or a reboot never drops selective filters
    // on resume. Remove stale snapshots when a subsequent job omits `-filelist`.
    let saved_filelist = omega_dir.join("filelist.txt");
    let logical_filelist = req.output_dir.join(".omega/filelist.txt");
    spec.request.filelist = match &req.filelist {
        Some(src) if src == &logical_filelist => Some(logical_filelist.clone()),
        Some(src) => {
            let owned_bytes;
            let bytes = match filelist_snapshot {
                Some(b) => b,
                None => {
                    owned_bytes = std::fs::read(src)?;
                    &owned_bytes
                }
            };
            crate::depot_config::write_atomic(&saved_filelist, bytes)?;
            Some(logical_filelist.clone())
        }
        None => {
            let _ = std::fs::remove_file(&saved_filelist);
            None
        }
    };
    // Persist the bound intent file (0600 atomic, same writer as the spec)
    // *before* the spec that binds it, so a crash can never leave a spec
    // referencing an intent that was not durably recorded first. Rewriting
    // identical intent on later saves is idempotent.
    if let Some(intent) = &spec.install_intent {
        let bytes = serde_json::to_vec_pretty(intent).map_err(io::Error::other)?;
        crate::depot_config::write_atomic(&omega_dir.join(INSTALL_INTENT_FILENAME), &bytes)?;
    } else if let Some(previous) = &previous_spec {
        // A fresh no-intent spec superseding the previous binding retires
        // the obsolete loose intent sidecar that binding owned (exact
        // ownership only — see `retire_loose_intent_if_owned`), before
        // the new spec lands, mirroring the ack retirement below. Without
        // this, a same-scope (e.g. same-GID verify) no-intent spec would
        // leave the old loose intent looking attributable to the new job.
        retire_loose_intent_if_owned(omega_dir, previous);
    }
    // A finalization ack belongs to exactly one (intent, job) binding.
    // When this save binds a different pair (a new attempt superseding a
    // completed job), the stale ack must not linger and block/confuse the
    // new attempt's ack. Same-pair saves (running -> completed) keep it.
    let ack_path = omega_dir.join(FINALIZATION_ACK_FILENAME);
    if let AckRead::Valid(existing) =
        FinalizationAck::read_with(omega_dir, |path| std::fs::read(path))
    {
        let bound_intent = spec.install_intent.as_ref().map(|i| i.intent_id.as_str());
        if existing.intent_id.as_deref() != bound_intent
            || existing.worker_job_id.as_deref() != spec.job_id.as_deref()
        {
            let _ = std::fs::remove_file(&ack_path);
        }
    }
    let json = serde_json::to_string_pretty(&spec).map_err(io::Error::other)?;
    crate::depot_config::write_atomic(&path, json.as_bytes())
}

/// Retire the loose `.omega/install-intent.json` sidecar iff it is
/// exactly owned by `previous` — its `intent_id` **and** `worker_job_id`
/// both equal the previous spec's bound intent/job pair. Anything else
/// (a newer attempt's loose intent that died before replacing the spec,
/// an unparseable/missing-identity file, a spec that bound no intent or
/// job) is left untouched: retirement never deletes a sidecar it cannot
/// prove obsolete. Best-effort like the ack/filelist retirements beside
/// it; callers run under the install lease, so no newer writer can be
/// mid-save.
fn retire_loose_intent_if_owned(omega_dir: &Path, previous: &JobSpecFile) {
    let (Some(previous_intent), Some(previous_job)) =
        (&previous.install_intent, previous.job_id.as_deref())
    else {
        return;
    };
    if previous_intent.intent_id.is_empty() || previous_job.is_empty() {
        return;
    }
    let loose_path = omega_dir.join(INSTALL_INTENT_FILENAME);
    let Ok(bytes) = crate::install_root::read_private(&loose_path) else {
        return;
    };
    let Ok(loose) = serde_json::from_slice::<InstallIntent>(&bytes) else {
        return;
    };
    if loose.intent_id == previous_intent.intent_id
        && loose.worker_job_id.as_deref() == Some(previous_job)
    {
        let _ = std::fs::remove_file(&loose_path);
    }
}

pub fn load_job_spec(output_dir: &Path) -> Result<JobSpecFile> {
    load_job_spec_in(&output_dir.join(".omega"))
}

/// Load the spec from a pinned `.omega` directory (the worker holds the
/// install root by directory handle; the public path-based loader above is
/// for callers outside a running job).
pub(crate) fn load_job_spec_in(omega_dir: &Path) -> Result<JobSpecFile> {
    let path = omega_dir.join("job.json");
    let text = std::fs::read_to_string(&path).map_err(|_| {
        OmegaError::Config(format!(
            "no job spec found at {} (nothing to resume)",
            path.display()
        ))
    })?;
    let spec: JobSpecFile = serde_json::from_str(&text)
        .map_err(|e| OmegaError::Config(format!("invalid job spec: {e}")))?;
    if spec.schema_version != JOB_SPEC_SCHEMA {
        return Err(OmegaError::Config(format!(
            "unsupported job spec schema {} (expected {JOB_SPEC_SCHEMA})",
            spec.schema_version
        )));
    }
    Ok(spec)
}

/// One depot whose latest journal run started but never completed.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct IncompleteDepot {
    pub depot_id: u32,
    pub manifest_id: u64,
}

/// Scan `.omega/journal.log` for depots with a `depot_started` record and
/// no matching `depot_completed` after it. Failed depots count as
/// incomplete (they are resumable); the most recent start wins.
///
/// Discovery is scoped to the **current saved job** when a job spec is
/// present: only the journal segment belonging to the spec's `job_id`
/// (from its `job_started` record to the next job boundary) is considered,
/// and only depots/manifests the spec actually requested count. A stale
/// open `depot_started` from a prior, uncompacted attempt (e.g. left behind
/// when a later successful job could only append its terminal record
/// because compaction failed) must not resurrect as incomplete. When no
/// spec is present, fall back to scanning the whole journal (legacy
/// journals written before specs, or an obstructed spec file whose journal
/// completions are still authoritative).
pub fn find_incomplete_jobs(output_dir: &Path) -> Vec<IncompleteDepot> {
    let path = output_dir.join(".omega").join("journal.log");
    let (records, _) = match crate::journal::replay(&path) {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    let spec = load_job_spec(output_dir).ok();
    let expected: Option<HashMap<u32, u64>> = spec.as_ref().map(|s| {
        s.request
            .depots
            .iter()
            .map(|d| (d.depot_id, d.manifest_id))
            .collect()
    });
    let mut start = 0usize;
    let mut end = records.len();
    let mut segment_found = false;
    if let Some(job_id) = spec.as_ref().and_then(|s| s.job_id.as_ref()) {
        if let Some(pos) = records
            .iter()
            .rposition(|r| r.kind == "job_started" && r.job_id.as_deref() == Some(job_id.as_str()))
        {
            segment_found = true;
            start = pos;
            // Segment ends at the next job boundary: a later job that
            // crashed before saving its spec must not leak its records
            // into this (still-current saved) job's discovery.
            if let Some(next) = records[pos + 1..]
                .iter()
                .position(|r| r.kind == "job_started")
            {
                end = pos + 1 + next;
            }
        }
    }
    if segment_found {
        if let Some(exp) = &expected {
            let mut completed: std::collections::HashSet<(u32, u64)> =
                std::collections::HashSet::new();
            for rec in &records[start..end] {
                if rec.kind == "depot_completed" {
                    if let (Some(did), Some(mid)) = (rec.depot_id, rec.manifest_id) {
                        if exp.get(&did) == Some(&mid) {
                            completed.insert((did, mid));
                        }
                    }
                }
            }
            let mut out: Vec<IncompleteDepot> = exp
                .iter()
                .filter(|(did, gid)| !completed.contains(&(**did, **gid)))
                .map(|(did, gid)| IncompleteDepot {
                    depot_id: *did,
                    manifest_id: *gid,
                })
                .collect();
            out.sort_by_key(|d| d.depot_id);
            return out;
        }
    }
    let matches_expected = |depot_id: u32, manifest_id: Option<u64>| -> bool {
        match (&expected, manifest_id) {
            (Some(exp), Some(mid)) => exp.get(&depot_id) == Some(&mid),
            (Some(exp), None) => exp.contains_key(&depot_id),
            (None, _) => true,
        }
    };
    let mut open: HashMap<u32, u64> = HashMap::new();
    for rec in &records[start..end] {
        let Some(depot_id) = rec.depot_id else {
            continue;
        };
        match rec.kind.as_str() {
            "depot_started" => {
                if matches_expected(depot_id, rec.manifest_id) {
                    if let Some(mid) = rec.manifest_id {
                        open.insert(depot_id, mid);
                    }
                }
            }
            "depot_completed" if matches_expected(depot_id, rec.manifest_id) => {
                open.remove(&depot_id);
            }
            _ => {}
        }
    }
    let mut out: Vec<IncompleteDepot> = open
        .into_iter()
        .map(|(depot_id, manifest_id)| IncompleteDepot {
            depot_id,
            manifest_id,
        })
        .collect();
    out.sort_by_key(|d| d.depot_id);
    out
}

/// The journal segment belonging to one execution `job_id`: from its
/// `job_started` record up to (excluding) the next `job_started`. Empty
/// when the journal holds no such segment (completions from other jobs —
/// e.g. a prior completed spec — never leak into this job's evidence).
pub(crate) fn job_segment<'a>(
    records: &'a [crate::journal::Record],
    job_id: &str,
) -> &'a [crate::journal::Record] {
    match records
        .iter()
        .rposition(|r| r.kind == "job_started" && r.job_id.as_deref() == Some(job_id))
    {
        Some(pos) => {
            let end = records[pos + 1..]
                .iter()
                .position(|r| r.kind == "job_started")
                .map(|n| pos + 1 + n)
                .unwrap_or(records.len());
            &records[pos..end]
        }
        None => &[],
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::{JournalWriter, Record};

    fn sample_req(out: &std::path::Path) -> JobRequest {
        let mut req = JobRequest::new(480, out.to_path_buf());
        req.depots = vec![DepotSpec {
            depot_id: 481,
            manifest_id: 3183503801510301321,
            manifest_path: out.join("481_1.manifest"),
            key_hex: "ab".repeat(32),
        }];
        req.proxy = Some("socks5://user:secret@127.0.0.1:1080".to_owned());
        req
    }

    #[test]
    fn spec_roundtrip_strips_key_and_proxy() {
        let dir = tempfile::tempdir().unwrap();
        let req = sample_req(dir.path());
        save_job_spec(dir.path(), &req, "running", Some("job-1".into())).unwrap();
        let raw = std::fs::read_to_string(spec_path(dir.path())).unwrap();
        assert!(
            !raw.contains("secret"),
            "proxy credentials must not persist"
        );
        assert!(
            !raw.contains(&"ab".repeat(32)),
            "depot key must not persist by default"
        );
        let spec = load_job_spec(dir.path()).unwrap();
        assert_eq!(spec.status, "running");
        assert!(spec.request.proxy_present);
        assert!(spec.request.depots[0].key_hex.is_empty());

        // Resume with the correct key (fingerprint must match).
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        assert!(spec.clone().into_request(&keys, None).is_err());
        let restored = spec
            .clone()
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap();
        assert_eq!(restored.depots[0].key_hex, "ab".repeat(32));
        assert_eq!(restored.proxy.as_deref(), Some("socks5h://127.0.0.1:1080"));

        // Wrong key is rejected by fingerprint.
        keys.insert(481, "cd".repeat(32));
        let error = spec
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap_err();
        assert!(error.to_string().contains("fingerprint"));
    }

    #[test]
    fn spec_roundtrip_persists_speed_limit_as_plain_request_setting() {
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        req.speed_limit_bps = Some(262_144);
        save_job_spec(dir.path(), &req, "running", Some("job-speed".into())).unwrap();

        let raw = std::fs::read_to_string(spec_path(dir.path())).unwrap();
        // Persisted plainly (it is not a secret), while key/proxy secrets
        // stay stripped exactly as before.
        assert!(
            raw.contains("\"speed_limit_bps\": 262144"),
            "speed cap must persist in the spec: {raw}"
        );
        assert!(
            !raw.contains("secret"),
            "proxy credentials must not persist"
        );
        assert!(
            !raw.contains(&"ab".repeat(32)),
            "depot key must not persist by default"
        );

        let spec = load_job_spec(dir.path()).unwrap();
        assert_eq!(spec.request.speed_limit_bps, 262_144);
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let restored = spec
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap();
        assert_eq!(
            restored.speed_limit_bps,
            Some(262_144),
            "resume must restore the saved cap as an explicit override"
        );

        // Default (no cap configured) persists 0 = unlimited.
        let dir2 = tempfile::tempdir().unwrap();
        let req2 = sample_req(dir2.path());
        save_job_spec(dir2.path(), &req2, "running", Some("job-default".into())).unwrap();
        let spec2 = load_job_spec(dir2.path()).unwrap();
        assert_eq!(spec2.request.speed_limit_bps, 0);
    }

    #[test]
    fn old_spec_without_speed_limit_field_loads_as_unlimited() {
        // Specs written before the speed-limit field existed have no
        // `speed_limit_bps` key at all: serde default 0 (unlimited), and
        // the restored request carries 0 — never an invented cap.
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        req.speed_limit_bps = Some(262_144);
        save_job_spec(dir.path(), &req, "running", Some("job-legacy".into())).unwrap();
        let path = spec_path(dir.path());
        let mut value: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        value["request"]
            .as_object_mut()
            .unwrap()
            .remove("speed_limit_bps");
        std::fs::write(&path, serde_json::to_string_pretty(&value).unwrap()).unwrap();

        let loaded = load_job_spec(dir.path()).unwrap();
        assert_eq!(loaded.request.speed_limit_bps, 0);
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let resumed = loaded
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap();
        assert_eq!(resumed.speed_limit_bps, Some(0));
    }

    #[test]
    fn restored_auto_concurrency_is_normalized_to_saved_max_concurrency() {
        // Legacy saved bounds (2, 2) alongside max_concurrency=1 (written
        // by the old widening `.max(2)` ceiling) must not resurrect as a
        // live concurrency of 2: restoring normalizes the saved AIMD
        // range against the saved max_concurrency.
        let dir = tempfile::tempdir().unwrap();
        let req = sample_req(dir.path());
        save_job_spec(dir.path(), &req, "running", Some("job-aimd".into())).unwrap();
        let path = spec_path(dir.path());
        let mut value: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        value["request"]["max_concurrency"] = serde_json::json!(1);
        value["request"]["auto_concurrency"] = serde_json::json!([2, 2]);
        std::fs::write(&path, serde_json::to_string_pretty(&value).unwrap()).unwrap();

        let loaded = load_job_spec(dir.path()).unwrap();
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let restored = loaded
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap();
        assert_eq!(restored.max_concurrency, 1);
        assert_eq!(
            restored.auto_concurrency,
            Some((1, 1)),
            "saved AIMD range must be normalized to the saved max_concurrency ceiling"
        );
    }

    #[test]
    fn restored_non_atomic_spec_cannot_become_a_request() {
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        req.non_atomic = true;
        save_job_spec(dir.path(), &req, "running", Some("job-na".into())).unwrap();
        let spec = load_job_spec(dir.path()).unwrap();
        assert!(spec.request.non_atomic);
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let error = spec
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap_err();
        let msg = error.to_string();
        assert!(msg.contains("non-atomic"), "{msg}");
        assert!(msg.contains("atomically"), "{msg}");
    }

    fn sample_intent() -> InstallIntent {
        InstallIntent {
            intent_id: "intent-1".into(),
            worker_job_id: None,
            schema_version: INSTALL_INTENT_SCHEMA,
            appid: "480".into(),
            game_name: "Sample".into(),
            installdir: String::new(),
            desired_depot_ids: vec!["481".into()],
            manifests: HashMap::from([("481".to_owned(), "3183503801510301321".to_owned())]),
            buildid: "123".into(),
            branch: "public".into(),
            pin_build: None,
            is_rollback: false,
            is_bundle_stale: false,
            is_dlc_only: false,
            selected_dlcs: Vec::new(),
            selected_files: Vec::new(),
            proxy_required: true,
            is_standalone: false,
        }
    }

    #[test]
    fn finalization_ack_parse_and_matches_spec() {
        let ack =
            match FinalizationAck::parse(br#"{"intent_id":"intent-1","worker_job_id":"job-1"}"#) {
                AckRead::Valid(ack) => ack,
                _ => panic!("valid ack bytes must parse as Valid"),
            };
        assert_eq!(ack.intent_id.as_deref(), Some("intent-1"));
        assert_eq!(ack.worker_job_id.as_deref(), Some("job-1"));
        assert!(ack.matches_pair("intent-1", "job-1"));
        assert!(!ack.matches_pair("intent-1", "job-2"));

        // Non-string fields keep the previous Value/as_str semantics:
        // they parse, but bind nothing.
        let loose = match FinalizationAck::parse(br#"{"intent_id":1}"#) {
            AckRead::Valid(ack) => ack,
            _ => panic!("non-string ack fields must still parse as Valid"),
        };
        assert_eq!(loose.intent_id, None);
        assert_eq!(loose.worker_job_id, None);

        // Corrupt JSON stays distinguishable from a missing ack.
        assert!(matches!(
            FinalizationAck::parse(b"{not json"),
            AckRead::InvalidJson(_)
        ));
        let dir = tempfile::tempdir().unwrap();
        assert!(matches!(
            FinalizationAck::read_in(dir.path()),
            AckRead::Missing
        ));

        let mut req = sample_req(dir.path());
        req.install_intent = Some(sample_intent());
        let spec = JobSpecFile::from_request(&req, "completed", Some("job-1".into()), false);
        assert!(ack.matches_spec(&spec));
        let no_intent = FinalizationAck {
            intent_id: None,
            worker_job_id: Some("job-1".into()),
        };
        assert!(!no_intent.matches_spec(&spec));

        // Both-None intent matches; a spec with no job id never does.
        let bare_spec = JobSpecFile::from_request(
            &sample_req(dir.path()),
            "completed",
            Some("job-1".into()),
            false,
        );
        assert!(no_intent.matches_spec(&bare_spec));
        let jobless = JobSpecFile::from_request(&sample_req(dir.path()), "running", None, false);
        assert!(!no_intent.matches_spec(&jobless));
    }

    #[test]
    fn spec_roundtrip_binds_install_intent_and_sticky_proxy() {
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        req.install_intent = Some(sample_intent());
        save_job_spec(dir.path(), &req, "running", Some("job-intent".into())).unwrap();

        let loaded = load_job_spec(dir.path()).unwrap();
        assert_eq!(loaded.install_intent, Some(sample_intent()));
        assert!(loaded.request.proxy_required);
        assert!(loaded.request.proxy_present);

        // Persisted intent file: bound content only — no key, no proxy URL.
        let intent_path = dir.path().join(".omega").join(INSTALL_INTENT_FILENAME);
        let intent_raw = std::fs::read_to_string(&intent_path).unwrap();
        assert!(intent_raw.contains("intent-1"), "{intent_raw}");
        assert!(!intent_raw.contains("secret"), "{intent_raw}");
        assert!(!intent_raw.contains(&"ab".repeat(32)), "{intent_raw}");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&intent_path)
                .unwrap()
                .permissions()
                .mode();
            assert_eq!(mode & 0o777, 0o600, "intent file must be 0600");
        }

        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        // No consent: sticky requirement (proxy + intent) refuses direct.
        assert!(loaded.clone().into_request(&keys, None).is_err());
        // Per-attempt direct consent: runs direct this attempt, but the
        // requirement is carried into the restored request untouched.
        let resumed = loaded
            .into_request_with_direct_resume(&keys, None, true)
            .unwrap();
        assert!(resumed.proxy.is_none());
        assert!(
            resumed.proxy_required,
            "consent must not downgrade proxy_required"
        );
        assert!(resumed.allow_direct_resume);
        assert_eq!(resumed.install_intent, Some(sample_intent()));

        // Spec saved during the direct attempt: still sticky.
        save_job_spec(dir.path(), &resumed, "failed", Some("job-2".into())).unwrap();
        let loaded2 = load_job_spec(dir.path()).unwrap();
        assert!(loaded2.request.proxy_required);
        assert!(!loaded2.request.proxy_present);
    }

    #[test]
    fn fsync_pinned_dir_propagates_actual_fd_errors() {
        // Real directory: sync succeeds.
        let dir = tempfile::tempdir().unwrap();
        fsync_pinned_dir(dir.path()).unwrap();
        // Real failing fd: /dev/full refuses fsync (EINVAL on Linux).
        // The exact production helper used by the existing-ack and
        // engine-suppression branches must propagate it — callers
        // translate that to an io error and leave the ack intact,
        // rather than returning Ok / suppressing on a visible-but-
        // undurable ack. A faulty-filesystem EIO cannot be injected
        // into a pinned temp dir in-process; this actual fd error is
        // the available seam-level proof.
        #[cfg(unix)]
        if std::fs::File::open("/dev/full").is_ok() {
            assert!(
                fsync_pinned_dir(Path::new("/dev/full")).is_err(),
                "/dev/full fsync must fail and propagate"
            );
        }
    }

    #[test]
    fn nointent_supersede_retires_owned_loose_intent_but_never_newer() {
        // Owned: loose sidecar exactly matching the previous spec's bound
        // (intent, job) pair is retired by a fresh no-intent supersede.
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        let mut intent = sample_intent();
        intent.worker_job_id = Some("job-old".into());
        req.install_intent = Some(intent);
        save_job_spec(dir.path(), &req, "completed", Some("job-old".into())).unwrap();
        let loose = dir.path().join(".omega").join(INSTALL_INTENT_FILENAME);
        assert!(loose.exists(), "seeded loose intent must exist");

        let fresh = sample_req(dir.path());
        assert!(fresh.install_intent.is_none());
        save_job_spec(dir.path(), &fresh, "running", Some("job-new".into())).unwrap();
        assert!(
            !loose.exists(),
            "no-intent supersede must retire the loose intent owned by the previous spec"
        );
        assert!(load_job_spec(dir.path()).unwrap().install_intent.is_none());

        // Never newer: a loose sidecar that does NOT match the previous
        // spec's bound pair (a newer attempt died before replacing the
        // spec) is preserved byte-for-byte.
        let dir2 = tempfile::tempdir().unwrap();
        let mut req2 = sample_req(dir2.path());
        let mut intent2 = sample_intent();
        intent2.worker_job_id = Some("job-old".into());
        req2.install_intent = Some(intent2);
        save_job_spec(dir2.path(), &req2, "completed", Some("job-old".into())).unwrap();
        let loose2 = dir2.path().join(".omega").join(INSTALL_INTENT_FILENAME);
        let mut newer = sample_intent();
        newer.intent_id = "intent-newer".into();
        newer.worker_job_id = Some("job-newer".into());
        let newer_bytes = serde_json::to_vec_pretty(&newer).unwrap();
        std::fs::write(&loose2, &newer_bytes).unwrap();

        let fresh2 = sample_req(dir2.path());
        save_job_spec(dir2.path(), &fresh2, "running", Some("job-new2".into())).unwrap();
        assert_eq!(
            std::fs::read(&loose2).unwrap(),
            newer_bytes,
            "a loose intent not owned by the superseded spec must never be deleted"
        );
    }

    #[test]
    fn old_spec_without_intent_fields_still_loads_and_resumes() {
        let dir = tempfile::tempdir().unwrap();
        let req = sample_req(dir.path());
        save_job_spec(dir.path(), &req, "running", Some("job-old".into())).unwrap();
        let path = spec_path(dir.path());
        let mut value: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        value.as_object_mut().unwrap().remove("install_intent");
        value["request"]
            .as_object_mut()
            .unwrap()
            .remove("proxy_required");
        std::fs::write(&path, serde_json::to_string_pretty(&value).unwrap()).unwrap();

        let loaded = load_job_spec(dir.path()).unwrap();
        assert!(loaded.install_intent.is_none());
        assert!(!loaded.request.proxy_required);
        assert!(
            loaded.request.proxy_present,
            "legacy proxy_present survives"
        );
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let resumed = loaded
            .into_request(&keys, Some("socks5h://127.0.0.1:1080".into()))
            .unwrap();
        assert!(
            resumed.proxy_required,
            "legacy proxy_present implies sticky"
        );
    }

    #[test]
    fn staged_intent_loader_rejects_unknown_fields_and_invalid_values() {
        let dir = tempfile::tempdir().unwrap();
        let write = |name: &str, value: serde_json::Value| {
            let p = dir.path().join(name);
            std::fs::write(&p, serde_json::to_string(&value).unwrap()).unwrap();
            p
        };
        let valid: serde_json::Value = serde_json::to_value(sample_intent()).unwrap();
        assert_eq!(
            load_staged_intent_file(&write("ok.json", valid.clone())).unwrap(),
            sample_intent()
        );

        let mut smuggled = valid.clone();
        smuggled["proxy_url"] = serde_json::json!("socks5://127.0.0.1:9");
        let err = load_staged_intent_file(&write("smuggled.json", smuggled)).unwrap_err();
        assert!(err.to_string().contains("unknown field"), "{err}");

        let mut bad_id = valid.clone();
        bad_id["intent_id"] = serde_json::json!("bad/id");
        let err = load_staged_intent_file(&write("badid.json", bad_id)).unwrap_err();
        assert!(err.to_string().contains("intent_id"), "{err}");

        let mut bad_schema = valid;
        bad_schema["schema_version"] = serde_json::json!(99);
        let err = load_staged_intent_file(&write("badschema.json", bad_schema)).unwrap_err();
        assert!(err.to_string().contains("schema"), "{err}");
    }

    #[test]
    fn incomplete_scan_finds_unfinished_depot() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".omega").join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::depot_started(481, 100)).unwrap();
            w.write_record(&Record::file_completed(481, 100, "a.bin", 10, Some(1)))
                .unwrap();
            w.write_record(&Record::depot_started(732, 200)).unwrap();
            w.write_record(&Record::depot_completed(732, 200, 55))
                .unwrap();
            w.sync().unwrap();
        }
        let open = find_incomplete_jobs(dir.path());
        assert_eq!(open.len(), 1);
        assert_eq!(open[0].depot_id, 481);
        assert_eq!(open[0].manifest_id, 100);
    }

    fn save_spec_for_job(
        dir: &std::path::Path,
        job_id: &str,
        depot_id: u32,
        gid: u64,
        status: &str,
    ) {
        let mut req = sample_req(dir);
        req.depots = vec![DepotSpec {
            depot_id,
            manifest_id: gid,
            manifest_path: dir.join(format!("{depot_id}_{gid}.manifest")),
            key_hex: "ab".repeat(32),
        }];
        save_job_spec(dir, &req, status, Some(job_id.to_owned())).unwrap();
    }

    #[test]
    fn incomplete_scan_ignores_stale_open_depot_from_prior_uncompacted_job() {
        // Prior job A started depot 481 and never completed it; its journal
        // was never compacted (e.g. the next job's compaction failed and it
        // only appended job_finished). Current saved job B completed 732.
        // Discovery scoped to B must not resurrect stale 481.
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".omega").join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::job_started("old-job", 1)).unwrap();
            w.write_record(&Record::depot_started(481, 100)).unwrap();
            w.write_record(&Record::job_finished("old-job", false))
                .unwrap();
            w.write_record(&Record::job_started("new-job", 1)).unwrap();
            w.write_record(&Record::depot_started(732, 200)).unwrap();
            w.write_record(&Record::depot_completed(732, 200, 55))
                .unwrap();
            w.write_record(&Record::job_finished("new-job", true))
                .unwrap();
            w.sync().unwrap();
        }
        save_spec_for_job(dir.path(), "new-job", 732, 200, "completed");
        assert!(
            find_incomplete_jobs(dir.path()).is_empty(),
            "stale open depot from prior job must be ignored"
        );
    }

    #[test]
    fn incomplete_scan_scoped_to_current_job_after_prior_failed_attempt() {
        // Uncompacted prior failed attempt (481 open) followed by the
        // current job still working on its expected depot 732: only the
        // current job's open depot is reported.
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".omega").join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::job_started("old-job", 1)).unwrap();
            w.write_record(&Record::depot_started(481, 100)).unwrap();
            w.write_record(&Record::job_finished("old-job", false))
                .unwrap();
            w.write_record(&Record::job_started("new-job", 1)).unwrap();
            w.write_record(&Record::depot_started(732, 200)).unwrap();
            w.write_record(&Record::file_completed(732, 200, "b.bin", 20, Some(2)))
                .unwrap();
            w.sync().unwrap();
        }
        save_spec_for_job(dir.path(), "new-job", 732, 200, "running");
        let open = find_incomplete_jobs(dir.path());
        assert_eq!(open.len(), 1, "only the current job's depot: {open:?}");
        assert_eq!(open[0].depot_id, 732);
        assert_eq!(open[0].manifest_id, 200);
    }

    #[test]
    fn save_job_spec_snapshots_filelist_and_clears_when_unset() {
        let dir = tempfile::tempdir().unwrap();
        let tmp_fl_dir = tempfile::tempdir().unwrap();
        let tmp_fl = tmp_fl_dir.path().join("selective_filelist_481.txt");
        std::fs::write(&tmp_fl, "bin/game.exe\nassets/*.pak\n").unwrap();

        let mut req = sample_req(dir.path());
        req.filelist = Some(tmp_fl.clone());
        save_job_spec(dir.path(), &req, "running", Some("job-fl".into())).unwrap();

        // Simulate ASSella's _cleanup_temp_files / reboot wiping /tmp.
        std::fs::remove_file(&tmp_fl).unwrap();
        let loaded = load_job_spec(dir.path()).unwrap();
        let persisted = loaded.request.filelist.expect("persisted filelist path");
        assert!(persisted.ends_with(".omega/filelist.txt"), "{persisted:?}");
        assert_eq!(
            std::fs::read_to_string(&persisted).unwrap(),
            "bin/game.exe\nassets/*.pak\n"
        );

        // Next full job (filelist = None) clears the stale snapshot.
        req.filelist = None;
        save_job_spec(dir.path(), &req, "running", Some("job-full".into())).unwrap();
        let loaded2 = load_job_spec(dir.path()).unwrap();
        assert!(loaded2.request.filelist.is_none());
        assert!(!persisted.exists());
    }

    #[test]
    fn intent_selective_filter_must_match_job_filelist() {
        let dir = tempfile::tempdir().unwrap();
        let mut intent = sample_intent();
        intent.selected_files = vec!["bin/game.exe".to_owned()];
        let mut req = sample_req(dir.path());

        // No filter at all: refuse (would download the whole depot).
        let err = intent.validate_against(&req).unwrap_err();
        assert!(err.contains("refusing to download unfiltered"), "{err}");

        // Different filter: refuse.
        let fl = dir.path().join("filter.txt");
        std::fs::write(&fl, "other/file.bin\n").unwrap();
        req.filelist = Some(fl.clone());
        let err = intent.validate_against(&req).unwrap_err();
        assert!(err.contains("does not match"), "{err}");

        // Exact filter: passes.
        std::fs::write(&fl, "bin/game.exe\n").unwrap();
        intent.validate_against(&req).unwrap();

        // Regex and mixed selections are verified strictly for normalized
        // equality (unfiltered, broadened regex, and mismatched regexes fail).
        intent.selected_files = vec!["regex:^bin/../game$".to_owned()];
        intent.validate().unwrap();
        intent.selected_files = vec!["regex:[".to_owned()];
        assert!(intent.validate().is_err());
        intent.selected_files = vec!["bin/../game".to_owned()];
        assert!(intent.validate().is_err());
        let fl_path = fl.clone();
        intent.selected_files = vec!["regex:^bin/.*".to_owned(), "data\\a.txt".to_owned()];
        req.filelist = None;
        assert!(intent.validate_against(&req).is_err());

        std::fs::write(&fl_path, "regex:.*\n").unwrap();
        req.filelist = Some(fl_path.clone());
        let err = intent.validate_against(&req).unwrap_err();
        assert!(err.contains("does not match"), "{err}");

        std::fs::write(&fl_path, "regex:^bin/.*\ndata/a.txt\n").unwrap();
        intent.validate_against(&req).unwrap();
    }

    #[test]
    fn incomplete_scan_reports_prep_failed_depot_without_start() {
        // Depot 481 completed; depot 482 failed during manifest prep
        // (depot_failed, never depot_started). Requested-minus-completed
        // must report 482 — the old open-start scan silently dropped it.
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".omega").join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::job_started("job-pf", 2)).unwrap();
            w.write_record(&Record::depot_completed(481, 100, 55))
                .unwrap();
            w.write_record(&Record::depot_failed(482, "manifest prep failed"))
                .unwrap();
            w.sync().unwrap();
        }
        let mut req = sample_req(dir.path());
        req.depots = vec![
            DepotSpec {
                depot_id: 481,
                manifest_id: 100,
                manifest_path: dir.path().join("481_100.manifest"),
                key_hex: "ab".repeat(32),
            },
            DepotSpec {
                depot_id: 482,
                manifest_id: 200,
                manifest_path: dir.path().join("482_200.manifest"),
                key_hex: "cd".repeat(32),
            },
        ];
        save_job_spec(dir.path(), &req, "failed", Some("job-pf".into())).unwrap();
        let open = find_incomplete_jobs(dir.path());
        assert_eq!(open.len(), 1, "only prep-failed depot remains: {open:?}");
        assert_eq!(open[0].depot_id, 482);
        assert_eq!(open[0].manifest_id, 200);
    }

    #[test]
    fn loads_legacy_lancache_spec_without_fallback_cell_id_and_roundtrips_nonzero() {
        let dir = tempfile::tempdir().unwrap();
        let mut req = sample_req(dir.path());
        req.proxy = None;
        req.proxy_required = false;
        req.servers = ServerSource::Lancache;
        req.fallback_cell_id = 141;
        save_job_spec(dir.path(), &req, "running", Some("lan-141".into())).unwrap();

        let path = spec_path(dir.path());
        let mut value: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        value["request"]
            .as_object_mut()
            .unwrap()
            .remove("fallback_cell_id");
        std::fs::write(&path, serde_json::to_string_pretty(&value).unwrap()).unwrap();

        let loaded = load_job_spec(dir.path()).unwrap();
        assert!(matches!(loaded.request.servers, ServerSource::Lancache));
        assert_eq!(loaded.request.fallback_cell_id, 0);

        save_job_spec(dir.path(), &req, "running", Some("lan-141".into())).unwrap();
        let loaded2 = load_job_spec(dir.path()).unwrap();
        let mut keys = HashMap::new();
        keys.insert(481, "ab".repeat(32));
        let restored = loaded2.into_request(&keys, None).unwrap();
        assert_eq!(restored.fallback_cell_id, 141);
    }
}
