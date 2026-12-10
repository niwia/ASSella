//! Installation-wide path ownership, including unrequested installed depots.
//! Overlay order is durable: resuming a subset must not give that subset a
//! new precedence over sibling depots which already completed.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;

use crate::depot_config::DepotConfig;
use crate::error::{OmegaError, Result};
use crate::filter::FileFilter;
use crate::install_root::InstallRoot;
use crate::manifest::DepotManifest;
use crate::planner::sanitize_rel_path;
use crate::types::DepotId;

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
        let requested_ids: HashSet<_> = requested.iter().map(|(id, _)| *id).collect();
        let mut unknown_legacy = HashSet::new();
        for entry in std::fs::read_dir(root.config())? {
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
                let (_, key) = installed.get_installed(DepotId(id)).ok_or_else(|| {
                    OmegaError::Config(format!("cannot recover installed key for depot {id}"))
                })?;
                let name = format!("{id}_{}.manifest", info.manifest_id);
                let bytes = crate::install_root::read_private(&root.manifests().join(&name))
                    .or_else(|_| crate::install_root::read_private(&root.config().join(&name)))?;
                crate::engine::load_manifest(&bytes, &key)?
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
        let mut physical: HashMap<Destination, u32> = HashMap::new();
        let mut logical = Vec::new();
        for (_, id, paths) in declarations {
            let mut seen = HashSet::new();
            for rel in paths {
                // Pin/create parents before scheduling any writers. This also
                // catches aliases into private namespaces before content work.
                let destination = match root.content(&rel, true) {
                    Ok(path) => path.identity()?,
                    // run_depot reports this path as a depot-local failure.
                    Err(_) if requested_ids.contains(&id) => {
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
