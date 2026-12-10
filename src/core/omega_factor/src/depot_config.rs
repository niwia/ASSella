//! Install state: `.DepotDownloader/depot.json` + saved manifests.
//! Format-compatible with the layout steamroom-client used (same JSON
//! shape and directory layout), now omega-owned.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::types::{hex_decode, hex_encode, DepotId, DepotKey, ManifestId};

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct DepotInfo {
    pub manifest_id: u64,
    pub depot_key: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub installing: Option<u64>,
}

#[derive(Debug, Default, Serialize, Deserialize)]
pub struct DepotConfig {
    pub depots: HashMap<u32, DepotInfo>,
}

/// Write `data` to `path` atomically (tempfile in the same directory +
/// rename), so a crash mid-write never leaves a torn file at `path`.
pub(crate) fn write_atomic(path: &Path, data: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    let parent = path.parent().unwrap_or(Path::new("."));
    let tmp = parent.join(format!(
        ".tmp-{}-{}",
        path.file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default(),
        std::process::id()
    ));
    {
        let mut f = std::fs::File::create(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
    }
    std::fs::rename(&tmp, path)?;
    if let Ok(d) = std::fs::File::open(parent) {
        let _ = d.sync_all();
    }
    Ok(())
}

const CONFIG_DIR: &str = ".DepotDownloader";
const LEGACY_CONFIG_DIR: &str = ".depotdownloader";

impl DepotConfig {
    pub fn config_dir(install_dir: &Path) -> PathBuf {
        install_dir.join(CONFIG_DIR)
    }

    fn read_config_dir(install_dir: &Path) -> PathBuf {
        let canonical = install_dir.join(CONFIG_DIR);
        if canonical.exists() {
            return canonical;
        }
        let legacy = install_dir.join(LEGACY_CONFIG_DIR);
        if legacy.exists() {
            return legacy;
        }
        canonical
    }

    pub fn config_path(install_dir: &Path) -> PathBuf {
        Self::config_dir(install_dir).join("depot.json")
    }

    fn manifests_dir(install_dir: &Path) -> PathBuf {
        Self::config_dir(install_dir).join("manifests")
    }

    pub fn load(install_dir: &Path) -> Self {
        let path = Self::read_config_dir(install_dir).join("depot.json");
        std::fs::read_to_string(&path)
            .ok()
            .and_then(|data| serde_json::from_str(&data).ok())
            .unwrap_or_default()
    }

    pub fn save(&self, install_dir: &Path) -> Result<(), std::io::Error> {
        let dir = Self::config_dir(install_dir);
        std::fs::create_dir_all(&dir)?;
        let json = serde_json::to_string_pretty(self).map_err(std::io::Error::other)?;
        // Atomic tmp+rename: a crash mid-write must not leave torn JSON
        // that `load` silently defaults to empty (which would then
        // overwrite other depots' installed key/manifest mappings on the
        // next save).
        write_atomic(&Self::config_path(install_dir), json.as_bytes())
    }

    pub fn is_installing(&self, depot_id: DepotId) -> Option<ManifestId> {
        self.depots
            .get(&depot_id.0)
            .and_then(|info| info.installing.map(ManifestId))
    }

    pub fn get_installed(&self, depot_id: DepotId) -> Option<(ManifestId, DepotKey)> {
        let info = self.depots.get(&depot_id.0)?;
        let key_bytes = hex_decode(&info.depot_key)?;
        if key_bytes.len() != 32 {
            return None;
        }
        let mut key = [0u8; 32];
        key.copy_from_slice(&key_bytes);
        Some((ManifestId(info.manifest_id), DepotKey(key)))
    }

    pub fn set_installing(
        &mut self,
        depot_id: DepotId,
        manifest_id: ManifestId,
        depot_key: &DepotKey,
    ) {
        let entry = self.depots.entry(depot_id.0).or_insert_with(|| DepotInfo {
            manifest_id: 0,
            depot_key: hex_encode(&depot_key.0),
            installing: None,
        });
        entry.depot_key = hex_encode(&depot_key.0);
        entry.installing = Some(manifest_id.0);
    }

    pub fn set_installed(
        &mut self,
        depot_id: DepotId,
        manifest_id: ManifestId,
        depot_key: &DepotKey,
    ) {
        self.depots.insert(
            depot_id.0,
            DepotInfo {
                manifest_id: manifest_id.0,
                depot_key: hex_encode(&depot_key.0),
                installing: None,
            },
        );
    }

    /// Save decompressed manifest bytes (protobuf sections, pre-filename-decryption).
    pub fn save_manifest_decompressed(
        install_dir: &Path,
        depot_id: DepotId,
        manifest_id: ManifestId,
        data: &[u8],
    ) -> Result<(), std::io::Error> {
        let dir = Self::manifests_dir(install_dir);
        std::fs::create_dir_all(&dir)?;
        write_atomic(
            &dir.join(format!("{}_{}.manifest", depot_id.0, manifest_id.0)),
            data,
        )
    }

    pub fn load_manifest_decompressed(
        install_dir: &Path,
        depot_id: DepotId,
        manifest_id: ManifestId,
    ) -> Option<Vec<u8>> {
        let path = Self::read_config_dir(install_dir)
            .join("manifests")
            .join(format!("{}_{}.manifest", depot_id.0, manifest_id.0));
        std::fs::read(&path).ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roundtrip_installed_manifest() {
        let dir = tempfile::tempdir().unwrap();
        let mut cfg = DepotConfig::load(dir.path());
        let key = DepotKey([7u8; 32]);
        cfg.set_installing(DepotId(481), ManifestId(100), &key);
        cfg.save(dir.path()).unwrap();
        assert_eq!(
            DepotConfig::load(dir.path()).is_installing(DepotId(481)),
            Some(ManifestId(100))
        );
        DepotConfig::save_manifest_decompressed(
            dir.path(),
            DepotId(481),
            ManifestId(100),
            b"bytes",
        )
        .unwrap();

        let mut cfg = DepotConfig::load(dir.path());
        cfg.set_installed(DepotId(481), ManifestId(100), &key);
        cfg.save(dir.path()).unwrap();

        let loaded = DepotConfig::load(dir.path());
        let (mid, k) = loaded.get_installed(DepotId(481)).unwrap();
        assert_eq!(mid, ManifestId(100));
        assert_eq!(k, key);
        assert_eq!(loaded.is_installing(DepotId(481)), None);
        assert_eq!(
            DepotConfig::load_manifest_decompressed(dir.path(), DepotId(481), ManifestId(100))
                .unwrap(),
            b"bytes"
        );
    }
}
