//! Installation-wide path ownership, including unrequested installed depots.
//! Overlay order is durable: resuming a subset must not give that subset a
//! new precedence over sibling depots which already completed.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;

use crate::depot_config::DepotConfig;
use crate::error::{OmegaError, Result};
use crate::filter::FileFilter;
use crate::install_root::{InstallRoot, ReadRoot};
use crate::manifest::DepotManifest;
use crate::planner::sanitize_rel_path;
use crate::types::{DepotId, ManifestId};

type Destination = (PathBuf, std::ffi::OsString);

pub(crate) struct InstallPlan {
    pub(crate) owners: HashMap<PathBuf, u32>,
    pub(crate) orders: HashMap<u32, u64>,
    pub(crate) keep_files: HashSet<PathBuf>,
    pub(crate) unknown_legacy: Vec<u32>,
}

impl InstallPlan {
    pub(crate) fn build(
        root: &InstallRoot,
        installed: &DepotConfig,
        requested: &[(u32, &DepotManifest)],
        filter: &FileFilter,
        selective: bool,
    ) -> Result<Self> {
        Self::build_inner(root, installed, requested, filter, selective, true)
    }

    /// Read-only variant: never creates directories. Ownership for paths
    /// whose parents do not exist yet falls back to lexical (sanitized
    /// relative) destinations, so owners/keep_files/orders still compute
    /// deterministically for a not-yet-created tree.
    pub(crate) fn build_readonly(
        root: &ReadRoot,
        installed: &DepotConfig,
        requested: &[(u32, &DepotManifest)],
        filter: &FileFilter,
        selective: bool,
    ) -> Result<Self> {
        Self::build_inner(root, installed, requested, filter, selective, false)
    }

    fn build_inner(
        root: &ReadRoot,
        installed: &DepotConfig,
        requested: &[(u32, &DepotManifest)],
        filter: &FileFilter,
        selective: bool,
        create_dirs: bool,
    ) -> Result<Self> {
        let requested_ids: HashSet<_> = requested.iter().map(|(id, _)| *id).collect();
        let mut unknown_legacy = HashSet::new();
        let entries = root
            .config
            .as_ref()
            .map(|d| std::fs::read_dir(d.path()))
            .transpose()?;
        for entry in entries.into_iter().flatten() {
            let entry = entry?;
            let name = entry.file_name();
            let Some((depot, gid)) = name
                .to_str()
                .and_then(|n| n.strip_suffix(".manifest"))
                .and_then(|n| n.split_once('_'))
            else {
                continue;
            };
            if let (Ok(id), Ok(_)) = (depot.parse::<u32>(), gid.parse::<u64>()) {
                if !requested_ids.contains(&id) && !installed.depots.contains_key(&id) {
                    unknown_legacy.insert(id);
                }
            }
        }
        let mut unknown_legacy: Vec<_> = unknown_legacy.into_iter().collect();
        unknown_legacy.sort_unstable();
        let mut next_order = installed
            .depots
            .values()
            .map(|d| d.install_order)
            .max()
            .unwrap_or(0);
        let mut orders = HashMap::new();
        let mut declarations: Vec<(u64, u32, Vec<PathBuf>)> = Vec::new();
        let mut keep_files = HashSet::new();

        // A legacy installation has no stable order. Treat existing siblings
        // as earlier overlays; new installs then receive monotonically newer
        // order values. New native records retain their original precedence.
        let mut existing_ids: Vec<_> = installed.depots.keys().copied().collect();
        existing_ids.sort_unstable();
        for id in existing_ids {
            let info = &installed.depots[&id];
            let order = if info.install_order == 0 {
                next_order += 1;
                next_order
            } else {
                info.install_order
            };
            orders.insert(id, order);
            if requested_ids.contains(&id) {
                continue;
            }
            let mut paths = if let Some(files) = &info.files {
                files
                    .iter()
                    .map(|p| sanitize_rel_path(p))
                    .collect::<Result<Vec<_>>>()?
            } else if info.manifest_id != 0 {
                let recovery_error = |reason: String| {
                    let gid = info.manifest_id;
                    OmegaError::Config(format!(
                        "cannot recover ownership of unrequested installed depot {id} \
                         (manifest {gid}): {reason}. Include depot {id} in a full update/verify \
                         with its manifest and valid depot key to rebuild ownership; \
                         verifying only the other depots cannot repair this record"
                    ))
                };
                let (_, key) = installed
                    .get_installed(DepotId(id))
                    .ok_or_else(|| recovery_error("missing or invalid saved depot key".into()))?;
                let name = format!("{id}_{}.manifest", info.manifest_id);
                let config = root
                    .config
                    .as_ref()
                    .ok_or_else(|| recovery_error("missing configuration directory".into()))?;
                let manifests = root.manifests.as_ref().unwrap_or(config);
                let bytes = crate::install_root::read_private(&manifests.path().join(&name))
                    .or_else(|_| crate::install_root::read_private(&config.path().join(&name)))
                    .map_err(|e| recovery_error(format!("cannot read cached {name}: {e}")))?;
                let manifest = crate::engine::load_manifest(&bytes, &key)
                    .map_err(|e| recovery_error(format!("cannot decode cached {name}: {e}")))?;
                if !manifest.matches_identity(DepotId(id), ManifestId(info.manifest_id)) {
                    return Err(recovery_error(format!(
                        "cached {name} metadata does not match the saved depot/manifest identity"
                    )));
                }
                manifest
                    .files
                    .iter()
                    .map(|f| sanitize_rel_path(&f.filename))
                    .collect::<Result<Vec<_>>>()?
            } else {
                Vec::new()
            };
            // Unfinished siblings are protected too; only a successful update
            // of their owning depot is allowed to retire these paths.
            for old in &info.pending_prune {
                paths.push(sanitize_rel_path(old)?);
            }
            keep_files.extend(paths.iter().cloned());
            declarations.push((order, id, paths));
        }
        for &(id, manifest) in requested {
            let order = *orders.entry(id).or_insert_with(|| {
                next_order += 1;
                next_order
            });
            let mut owned = Vec::new();
            for file in &manifest.files {
                // Invalid paths remain depot-local errors in run_depot.
                if let Ok(rel) = sanitize_rel_path(&file.filename) {
                    keep_files.insert(rel.clone());
                    if filter.matches(&file.filename) {
                        owned.push(rel);
                    }
                }
            }
            if selective {
                if let Some(info) = installed.depots.get(&id) {
                    if let Some(files) = &info.files {
                        for path in files {
                            keep_files.insert(sanitize_rel_path(path)?);
                        }
                    }
                    for path in &info.pending_prune {
                        keep_files.insert(sanitize_rel_path(path)?);
                    }
                }
            }
            declarations.push((order, id, owned));
        }
        declarations.sort_by_key(|(order, _, _)| *order);
        // Prepare all requested parents before comparing identities. Creating
        // a later directory can make an earlier dangling alias resolve; doing
        // these in one pass would miss duplicate destinations/overlay owners.
        // Errors stay depot-local, as in the identity pass below.
        // Skipped entirely for read-only builds (no directories are created;
        // missing parents fall back to lexical destinations below).
        if create_dirs {
            let mut pending: Vec<_> = declarations
                .iter()
                .filter(|(_, id, _)| requested_ids.contains(id))
                .flat_map(|(_, _, paths)| paths.iter())
                .collect();
            while !pending.is_empty() {
                let before = pending.len();
                pending.retain(|rel| root.content(rel, true).is_err());
                // A later successful parent can unlock a chain of dangling
                // aliases. Retry only unresolved paths, stopping on no progress.
                if pending.len() == before {
                    break;
                }
            }
        }
        let mut physical: HashMap<Destination, u32> = HashMap::new();
        let mut logical = Vec::new();
        for (_, id, paths) in declarations {
            let mut seen = HashSet::new();
            for rel in paths {
                // Identity comparison is read-only. A missing or obstructed
                // sibling parent cannot contain a retained file; keep its
                // logical declaration, but do not repair its tree.
                let destination = match root.content(&rel, false) {
                    Ok(path) => path.identity()?,
                    Err(e)
                        if !requested_ids.contains(&id)
                            && matches!(
                                e.kind(),
                                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                            ) =>
                    {
                        continue
                    }
                    // Read-only build with no directory to resolve: the
                    // sanitized relative path itself is the destination
                    // identity (parent + leaf), keeping owners deterministic.
                    Err(e)
                        if !create_dirs
                            && requested_ids.contains(&id)
                            && matches!(
                                e.kind(),
                                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                            ) =>
                    {
                        (
                            rel.parent().map(|p| p.to_path_buf()).unwrap_or_default(),
                            rel.file_name().unwrap_or(rel.as_os_str()).to_os_string(),
                        )
                    }
                    // run_depot reports this path as a depot-local failure.
                    Err(_) if create_dirs && requested_ids.contains(&id) => {
                        (PathBuf::from("!unresolved"), rel.as_os_str().to_os_string())
                    }
                    Err(e) => return Err(e.into()),
                };
                if !seen.insert(destination.clone()) && requested_ids.contains(&id) {
                    return Err(OmegaError::Manifest(format!(
                        "duplicate aliased destination in depot {id}: {}",
                        rel.display()
                    )));
                }
                physical.insert(destination.clone(), id);
                logical.push((rel, destination));
            }
        }
        let owners = logical
            .into_iter()
            .map(|(rel, destination)| (rel, physical[&destination]))
            .collect();
        Ok(Self {
            owners,
            orders,
            keep_files,
            unknown_legacy,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::manifest::{DepotManifest, ManifestFile};

    #[test]
    fn build_readonly_does_not_create_dirs() {
        let dir = tempfile::tempdir().unwrap();
        let root = InstallRoot::open(dir.path()).unwrap();
        let installed = DepotConfig::default();
        let manifest = DepotManifest::new(vec![ManifestFile::new("a/b/game.exe".into(), 3)]);
        let requested = vec![(481, &manifest)];
        let plan =
            InstallPlan::build_readonly(&root, &installed, &requested, &FileFilter::None, false)
                .unwrap();
        assert_eq!(plan.owners.get(&PathBuf::from("a/b/game.exe")), Some(&481));
        assert!(plan.keep_files.contains(&PathBuf::from("a/b/game.exe")));
        assert!(!dir.path().join("a").exists());
    }
}
