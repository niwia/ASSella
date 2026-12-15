use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use crate::error::{OmegaError, Result};
use crate::jobspec::job_segment;
use crate::journal::{JournalWriter, Record};
use crate::manifest::DepotManifest;
use crate::types::{DepotId, DepotKey, ManifestId};
use tokio::sync::{mpsc, Mutex};

use super::types::{
    load_manifest, parse_depot_key, DepotReport, DepotSpec, JobRequest, OmegaEvent,
};

// ---------------------------------------------------------------------------
// Job entry point
// ---------------------------------------------------------------------------

pub(super) struct PreparedDepot {
    pub(super) spec: DepotSpec,
    pub(super) key: DepotKey,
    pub(super) manifest_bytes: Vec<u8>,
    pub(super) manifest: DepotManifest,
}

/// Recovery-only planning (called under the install lease): depots whose
/// previous saved job segment already holds a durable `depot_completed`
/// for the exact requested depot+manifest are complete and must not be
/// re-executed. Returns (completed depot+manifest keys, seed reports for
/// them, and their prior journal lineage records excluding the terminal
/// completion — re-pushed under the new job so compaction retains the
/// evidence across retries). Empty unless `req.recover_incomplete`.
pub(super) fn recovery_plan(
    req: &JobRequest,
    existing_spec: Option<&crate::jobspec::JobSpecFile>,
    prior_records: &[Record],
) -> (HashSet<(u32, u64)>, Vec<DepotReport>, Vec<Record>) {
    let empty = || (HashSet::new(), Vec::new(), Vec::new());
    if !req.recover_incomplete {
        return empty();
    }
    let Some(previous_job_id) = req
        .expected_job_id
        .as_deref()
        .or_else(|| existing_spec.and_then(|s| s.job_id.as_deref()))
    else {
        return empty();
    };
    let segment = job_segment(prior_records, previous_job_id);
    let mut completed: HashSet<(u32, u64)> = HashSet::new();
    for rec in segment {
        if rec.kind == "depot_completed" {
            if let (Some(depot_id), Some(manifest_id)) = (rec.depot_id, rec.manifest_id) {
                completed.insert((depot_id, manifest_id));
            }
        }
    }
    if completed.is_empty() {
        return empty();
    }
    let manifest_matches = |rec: &Record, depot_id: u32, manifest_id: u64| {
        rec.depot_id == Some(depot_id)
            && (rec.manifest_id.is_none() || rec.manifest_id == Some(manifest_id))
    };
    let mut seed_reports = Vec::new();
    for depot in &req.depots {
        if !completed.contains(&(depot.depot_id, depot.manifest_id)) {
            continue;
        }
        let mut files: HashSet<&str> = HashSet::new();
        for rec in segment {
            if rec.kind == "file_completed"
                && manifest_matches(rec, depot.depot_id, depot.manifest_id)
            {
                if let Some(name) = &rec.name {
                    files.insert(name.as_str());
                }
            }
        }
        seed_reports.push(DepotReport {
            depot_id: depot.depot_id,
            manifest_id: depot.manifest_id,
            ok: true,
            message: String::new(),
            files_completed: files.len() as u64,
            files_skipped: 0,
            files_removed: 0,
            bytes_downloaded: 0,
        });
    }
    let lineage_records: Vec<Record> = segment
        .iter()
        .filter(|rec| {
            rec.kind != "depot_completed"
                && rec.depot_id.is_some_and(|depot_id| {
                    rec.manifest_id
                        .is_none_or(|m| completed.contains(&(depot_id, m)))
                        && completed.iter().any(|(d, _)| *d == depot_id)
                })
        })
        .cloned()
        .collect();
    (completed, seed_reports, lineage_records)
}

/// Validate bound resume-manifest bytes under the install lease (the
/// engine is the sole identity-check owner for consumed manifests; the
/// CLI only supplies the bytes). Every bound depot must be in this job
/// and its bytes must parse with depot/GID identity *present* and equal
/// to the requested depot/manifest — absent identity is rejected here
/// even though unbound legacy manifests may omit it. Called before any
/// journal/spec persistence, so a refusal leaves the saved spec (and any
/// prior finalization ack) untouched and the replacement path in the
/// request is never persisted unvalidated.
pub(super) fn validate_resume_manifest_bytes(req: &JobRequest) -> Result<()> {
    for (depot_id, bytes) in &req.resume_manifest_bytes {
        let Some(spec) = req.depots.iter().find(|d| d.depot_id == *depot_id) else {
            return Err(OmegaError::Config(format!(
                "resume manifest override for depot {depot_id} is not in this job; refusing to persist an unknown replacement"
            )));
        };
        let parsed = DepotManifest::parse(bytes).map_err(|e| {
            OmegaError::Config(format!(
                "cannot parse resume manifest override for depot {} at {}: {e}",
                spec.depot_id,
                spec.manifest_path.display()
            ))
        })?;
        if parsed.depot_id != Some(DepotId(spec.depot_id))
            || parsed.manifest_id != Some(ManifestId(spec.manifest_id))
        {
            return Err(OmegaError::Config(format!(
                "resume manifest override for depot {} identity does not match saved depot {} manifest {} (manifest carries depot {:?} manifest {:?}; replacement manifests must carry exact depot/GID identity)",
                spec.depot_id,
                spec.depot_id,
                spec.manifest_id,
                parsed.depot_id.map(|d| d.0),
                parsed.manifest_id.map(|m| m.0),
            )));
        }
    }
    Ok(())
}

fn prepare_one_depot(
    spec: &DepotSpec,
    bound_bytes: Option<Vec<u8>>,
) -> std::result::Result<PreparedDepot, String> {
    let key = parse_depot_key(&spec.key_hex).map_err(|e| e.to_string())?;
    let is_bound_replacement = bound_bytes.is_some();
    let manifest_bytes = match bound_bytes {
        Some(b) => b,
        None => std::fs::read(&spec.manifest_path)
            .map_err(|e| format!("cannot read manifest {}: {e}", spec.manifest_path.display()))?,
    };
    // The parsed manifest must actually be the depot/GID the caller
    // asked for: a wrong or appended manifest file would otherwise
    // download with this spec's key and have its bytes saved under the
    // spec GID, poisoning later CAS/delta reuse.
    let manifest = load_manifest(&manifest_bytes, &key)
        .and_then(|m| {
            if is_bound_replacement {
                // Bound replacement bytes were identity-validated under
                // the lease before persistence; re-assert strict identity
                // on the exact parsed manifest being consumed (absent
                // identity is a hard mismatch here, unlike unbound legacy
                // manifests below).
                if m.depot_id != Some(DepotId(spec.depot_id))
                    || m.manifest_id != Some(ManifestId(spec.manifest_id))
                {
                    return Err(OmegaError::Manifest(format!(
                        "resume manifest override for depot {} identity does not match saved depot {} manifest {}",
                        spec.depot_id, spec.depot_id, spec.manifest_id
                    )));
                }
            } else {
                if let Some(d) = m.depot_id {
                    if d.0 != spec.depot_id {
                        return Err(OmegaError::Manifest(format!(
                            "manifest depot_id {} does not match requested depot {}",
                            d.0, spec.depot_id
                        )));
                    }
                }
                if let Some(g) = m.manifest_id {
                    if g.0 != spec.manifest_id {
                        return Err(OmegaError::Manifest(format!(
                            "manifest_id {} does not match requested manifest {}",
                            g.0, spec.manifest_id
                        )));
                    }
                }
            }
            Ok(m)
        })
        .map_err(|e| e.to_string())?;
    Ok(PreparedDepot {
        spec: spec.clone(),
        key,
        manifest_bytes,
        manifest,
    })
}

pub(super) async fn prepare_depots(
    depots: &[DepotSpec],
    recovery_completed: &HashSet<(u32, u64)>,
    bound_manifest_bytes: &mut HashMap<u32, Vec<u8>>,
    journal: &Arc<Mutex<JournalWriter>>,
    events: &mpsc::Sender<OmegaEvent>,
) -> (Vec<PreparedDepot>, Vec<DepotReport>) {
    let mut prepared = Vec::new();
    let mut early_reports = Vec::new();
    for spec in depots {
        // Recovery-only: durably completed depots from the previous job are
        // carried as seed reports, never re-parsed or re-executed.
        if recovery_completed.contains(&(spec.depot_id, spec.manifest_id)) {
            continue;
        }
        let bound_bytes = bound_manifest_bytes.remove(&spec.depot_id);
        match prepare_one_depot(spec, bound_bytes) {
            Ok(prep) => prepared.push(prep),
            Err(msg) => {
                let mut j = journal.lock().await;
                let _ = j.write_record(&Record::depot_failed(spec.depot_id, &msg));
                let _ = events
                    .send(OmegaEvent::DepotFailed {
                        depot_id: spec.depot_id,
                        message: msg.clone(),
                    })
                    .await;
                early_reports.push(DepotReport {
                    depot_id: spec.depot_id,
                    manifest_id: spec.manifest_id,
                    ok: false,
                    message: msg,
                    files_completed: 0,
                    files_skipped: 0,
                    files_removed: 0,
                    bytes_downloaded: 0,
                });
            }
        }
    }
    (prepared, early_reports)
}
