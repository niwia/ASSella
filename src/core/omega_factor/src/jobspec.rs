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
//! - Proxy URLs are never persisted (they may embed credentials); resume
//!   re-supplies `-proxy` explicitly. `proxy_present` remembers that one
//!   was in effect.

use std::collections::HashMap;
use std::io;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};

use crate::engine::{DepotSpec, JobRequest, ServerSource};
use crate::error::{OmegaError, Result};

pub const JOB_SPEC_SCHEMA: u32 = 1;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct PersistedRequest {
    pub app_id: u32,
    pub depots: Vec<DepotSpec>,
    pub output_dir: PathBuf,
    pub max_concurrency: usize,
    pub auto_concurrency: Option<(usize, usize)>,
    pub verify: bool,
    pub non_atomic: bool,
    pub filelist: Option<PathBuf>,
    pub servers: ServerSource,
    pub proxy_present: bool,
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
                auto_concurrency: req.auto_concurrency,
                verify: req.verify,
                non_atomic: req.non_atomic,
                filelist: req.filelist.clone(),
                servers: req.servers.clone(),
                proxy_present: req.proxy.is_some(),
            },
            key_fingerprints: fingerprints,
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
        if self.request.proxy_present && proxy.is_none() {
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
        req.auto_concurrency = self.request.auto_concurrency;
        req.verify = self.request.verify;
        req.non_atomic = self.request.non_atomic;
        req.filelist = self.request.filelist.clone();
        req.servers = self.request.servers.clone();
        req.persist_keys = self.request.depots.iter().any(|d| !d.key_hex.is_empty());
        req.proxy = proxy;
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
    let path = omega_dir.join("job.json");
    let mut spec = JobSpecFile::from_request(req, status, job_id, req.persist_keys);
    // Snapshot external (often /tmp) selective filelists inside `.omega/filelist.txt`
    // so ASSella's post-exit temp cleanup or a reboot never drops selective filters
    // on resume. Remove stale snapshots when a subsequent job omits `-filelist`.
    let saved_filelist = omega_dir.join("filelist.txt");
    let logical_filelist = req.output_dir.join(".omega/filelist.txt");
    spec.request.filelist = match &req.filelist {
        Some(src) if src == &logical_filelist => Some(logical_filelist.clone()),
        Some(src) => {
            let bytes = std::fs::read(src)?;
            crate::depot_config::write_atomic(&saved_filelist, &bytes)?;
            Some(logical_filelist.clone())
        }
        None => {
            let _ = std::fs::remove_file(&saved_filelist);
            None
        }
    };
    let json = serde_json::to_string_pretty(&spec).map_err(io::Error::other)?;
    crate::depot_config::write_atomic(&path, json.as_bytes())
}

pub fn load_job_spec(output_dir: &Path) -> Result<JobSpecFile> {
    let path = spec_path(output_dir);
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
pub fn find_incomplete_jobs(output_dir: &Path) -> Vec<IncompleteDepot> {
    let path = output_dir.join(".omega").join("journal.log");
    let (records, _) = match crate::journal::replay(&path) {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    let mut open: HashMap<u32, u64> = HashMap::new();
    for rec in &records {
        let Some(depot_id) = rec.depot_id else {
            continue;
        };
        match rec.kind.as_str() {
            "depot_started" => {
                if let Some(mid) = rec.manifest_id {
                    open.insert(depot_id, mid);
                }
            }
            "depot_completed" => {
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
}
