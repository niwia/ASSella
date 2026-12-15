//! Installation filesystem capability and single-writer lease.
//!
//! On Linux directory handles pin every private directory and content parent.
//! Content resolution uses openat2(BENEATH | NO_MAGICLINKS), so an ancestor
//! symlink cannot redirect a later open/rename/unlink outside the installation.
//! Private directories never follow symlinks, including links within the tree.

use std::fs::{File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};

pub(crate) struct Directory {
    file: File,
    path: PathBuf,
}

impl Directory {
    fn from_file(file: File, fallback: PathBuf) -> Self {
        #[cfg(target_os = "linux")]
        let path = {
            use std::os::fd::AsRawFd;
            let _ = fallback;
            PathBuf::from(format!("/proc/self/fd/{}", file.as_raw_fd()))
        };
        #[cfg(not(target_os = "linux"))]
        let path = fallback;
        Self { file, path }
    }

    pub(crate) fn path(&self) -> &Path {
        &self.path
    }

    /// Open an existing child directory without creating anything.
    /// `Ok(None)` when the child does not exist.
    #[allow(dead_code)] // Used by open_readonly (Phase 6 foundation).
    fn existing_child(&self, name: &str) -> io::Result<Option<Self>> {
        #[cfg(unix)]
        {
            use rustix::fs::{openat, Mode, OFlags};
            match openat(
                &self.file,
                name,
                OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
                Mode::empty(),
            ) {
                Ok(fd) => Ok(Some(Self::from_file(fd.into(), self.path.join(name)))),
                Err(rustix::io::Errno::NOENT) => Ok(None),
                Err(e) => Err(e.into()),
            }
        }
        #[cfg(not(unix))]
        {
            let path = self.path.join(name);
            match std::fs::symlink_metadata(&path) {
                Ok(meta) if meta.file_type().is_symlink() => Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "symlink in private state directory",
                )),
                Ok(_) => Ok(Some(Self::from_file(File::open(&path)?, path))),
                Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
                Err(e) => Err(e),
            }
        }
    }

    fn private_child(&self, name: &str) -> io::Result<Self> {
        #[cfg(unix)]
        {
            use rustix::fs::{mkdirat, openat, Mode, OFlags};
            match mkdirat(&self.file, name, Mode::from_raw_mode(0o700)) {
                Ok(()) => self.file.sync_all()?,
                Err(rustix::io::Errno::EXIST) => {}
                Err(e) => return Err(e.into()),
            }
            let fd = openat(
                &self.file,
                name,
                OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
                Mode::empty(),
            )?;
            Ok(Self::from_file(fd.into(), self.path.join(name)))
        }
        #[cfg(not(unix))]
        {
            let path = self.path.join(name);
            match std::fs::symlink_metadata(&path) {
                Ok(meta) if meta.file_type().is_symlink() => {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "symlink in private state directory",
                    ))
                }
                Ok(_) => {}
                Err(e) if e.kind() == io::ErrorKind::NotFound => std::fs::create_dir(&path)?,
                Err(e) => return Err(e),
            }
            Ok(Self::from_file(File::open(&path)?, path))
        }
    }
}

pub(crate) struct InstallRoot {
    directory: Directory,
    canonical: PathBuf,
    omega: Directory,
    config: Directory,
    manifests: Directory,
    staging: Directory,
    _lock: File,
}

impl InstallRoot {
    pub(crate) fn open(path: &Path) -> io::Result<Self> {
        std::fs::create_dir_all(path)?;
        let canonical = std::fs::canonicalize(path)?;
        let directory = Directory::from_file(File::open(&canonical)?, canonical.clone());
        let omega = directory.private_child(".omega")?;
        // Validate both namespaces before writing even the lock file.
        let config_name = if std::fs::symlink_metadata(canonical.join(".DepotDownloader")).is_err()
            && std::fs::symlink_metadata(canonical.join(".depotdownloader")).is_ok()
        {
            ".depotdownloader"
        } else {
            ".DepotDownloader"
        };
        let config = directory.private_child(config_name)?;
        let mut options = OpenOptions::new();
        options.read(true).write(true).create(true).truncate(false);
        let lock = open_private(&omega.path().join("install.lock"), &mut options)?;
        match lock.try_lock() {
            Ok(()) => {}
            Err(std::fs::TryLockError::WouldBlock) => {
                return Err(io::Error::new(
                    io::ErrorKind::WouldBlock,
                    format!("install_busy: {}", canonical.display()),
                ))
            }
            Err(std::fs::TryLockError::Error(e)) => return Err(e),
        }
        let manifests = config.private_child("manifests")?;
        let staging = omega.private_child("staging")?;
        Ok(Self {
            directory,
            canonical,
            omega,
            config,
            manifests,
            staging,
            _lock: lock,
        })
    }

    /// Strictly non-creating open for read-only inspection (plan/diff):
    /// `Ok(None)` when there is no install state to read — `path/.omega/
    /// install.lock` absent, or any of `.omega`/config/`manifests`/
    /// `staging` missing. When present, existing directories are opened
    /// read-only and the lock file is held read-only without `try_lock`;
    /// nothing is created and nothing is locked exclusively.
    #[allow(dead_code)] // Phase 6 foundation; wired into plan/diff in a follow-up commit.
    pub(crate) fn open_readonly(path: &Path) -> io::Result<Option<Self>> {
        let canonical = match std::fs::canonicalize(path) {
            Ok(p) => p,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let directory = Directory::from_file(File::open(&canonical)?, canonical.clone());
        let Some(omega) = directory.existing_child(".omega")? else {
            return Ok(None);
        };
        let lock = match open_private(
            &omega.path().join("install.lock"),
            OpenOptions::new().read(true),
        ) {
            Ok(f) => f,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let config_name = if std::fs::symlink_metadata(canonical.join(".DepotDownloader")).is_ok() {
            ".DepotDownloader"
        } else if std::fs::symlink_metadata(canonical.join(".depotdownloader")).is_ok() {
            ".depotdownloader"
        } else {
            return Ok(None);
        };
        let Some(config) = directory.existing_child(config_name)? else {
            return Ok(None);
        };
        let Some(manifests) = config.existing_child("manifests")? else {
            return Ok(None);
        };
        let Some(staging) = omega.existing_child("staging")? else {
            return Ok(None);
        };
        Ok(Some(Self {
            directory,
            canonical,
            omega,
            config,
            manifests,
            staging,
            _lock: lock,
        }))
    }

    pub(crate) fn omega(&self) -> &Path {
        self.omega.path()
    }
    pub(crate) fn config(&self) -> &Path {
        self.config.path()
    }
    pub(crate) fn manifests(&self) -> &Path {
        self.manifests.path()
    }
    pub(crate) fn staging(&self, depot: u32) -> io::Result<Directory> {
        self.staging.private_child(&depot.to_string())
    }

    pub(crate) fn cleanup_staging(&self, depot: u32) -> io::Result<()> {
        // remove_dir_all does not follow symlinks; the parent capability is
        // held open, and only this completed depot's scratch state is retired.
        std::fs::remove_dir_all(self.staging.path().join(depot.to_string()))?;
        self.staging.file.sync_all()
    }

    /// A content parent resolved beneath the root, held open for the entire
    /// operation. The leaf is intentionally not followed: promotion/unlink
    /// acts on the directory entry rather than a symlink or hard-link target.
    pub(crate) fn content(&self, rel: &Path, create: bool) -> io::Result<ContentPath> {
        let rel = crate::planner::sanitize_rel_path(&rel.to_string_lossy())
            .map_err(|e| io::Error::new(io::ErrorKind::PermissionDenied, e))?;
        let parent = rel.parent().unwrap_or(Path::new(""));
        let dir = self.content_directory(parent, create)?;
        let leaf = rel
            .file_name()
            .ok_or_else(|| io::Error::other("missing file name"))?;
        let path = dir.path().join(leaf);
        Ok(ContentPath {
            directory: dir,
            path,
        })
    }

    pub(crate) fn content_directory(&self, rel: &Path, create: bool) -> io::Result<Directory> {
        #[cfg(target_os = "linux")]
        {
            use rustix::fs::{mkdirat, openat2, Mode, OFlags, ResolveFlags};
            let mut current = self.directory.file.try_clone()?;
            let mut prefix = PathBuf::new();
            for component in rel.components() {
                let std::path::Component::Normal(part) = component else {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "invalid directory path",
                    ));
                };
                prefix.push(part);
                let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
                let resolve = ResolveFlags::BENEATH | ResolveFlags::NO_MAGICLINKS;
                let fd = match openat2(&self.directory.file, &prefix, flags, Mode::empty(), resolve)
                {
                    Ok(fd) => fd,
                    Err(rustix::io::Errno::NOENT) if create => {
                        match mkdirat(&current, part, Mode::from_raw_mode(0o755)) {
                            Ok(()) => current.sync_all()?,
                            Err(rustix::io::Errno::EXIST) => {}
                            Err(e) => return Err(e.into()),
                        }
                        openat2(&self.directory.file, &prefix, flags, Mode::empty(), resolve)?
                    }
                    Err(e) => return Err(e.into()),
                };
                current = fd.into();
                // Reject aliases of private state, not only literal prefixes.
                let resolved = std::fs::read_link(
                    Directory::from_file(current.try_clone()?, PathBuf::new()).path(),
                )?;
                let within = resolved.strip_prefix(&self.canonical).map_err(|_| {
                    io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "content directory moved outside installation",
                    )
                })?;
                crate::planner::sanitize_rel_path(&within.to_string_lossy())
                    .map_err(|e| io::Error::new(io::ErrorKind::PermissionDenied, e))?;
            }
            Ok(Directory::from_file(current, self.canonical.join(rel)))
        }
        #[cfg(not(target_os = "linux"))]
        {
            if create {
                crate::planner::ensure_contained_dir(&self.canonical, rel)?;
            } else {
                crate::planner::verify_contained_existing_dirs(&self.canonical, rel)?;
            }
            let path = std::fs::canonicalize(self.canonical.join(rel))?;
            if !path.starts_with(&self.canonical) {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "escaping content directory",
                ));
            }
            if let Ok(relative) = path.strip_prefix(&self.canonical) {
                if !relative.as_os_str().is_empty() {
                    crate::planner::sanitize_rel_path(&relative.to_string_lossy())
                        .map_err(|e| io::Error::new(io::ErrorKind::PermissionDenied, e))?;
                }
            }
            Ok(Directory::from_file(File::open(&path)?, path))
        }
    }
}

impl Drop for InstallRoot {
    fn drop(&mut self) {
        // flock belongs to the open file description. A concurrent fork can
        // briefly retain a duplicate even with CLOEXEC; close alone would then
        // leave a finished job spuriously busy until that child reaches exec.
        // Arc<FileScope> guards ensure no blocking writer survives this drop.
        let _ = self._lock.unlock();
    }
}

pub(crate) struct ContentPath {
    directory: Directory,
    path: PathBuf,
}

impl ContentPath {
    pub(crate) fn path(&self) -> &Path {
        &self.path
    }
    pub(crate) fn sync_parent(&self) -> io::Result<()> {
        self.directory.file.sync_all()
    }
    pub(crate) fn identity(&self) -> io::Result<(PathBuf, std::ffi::OsString)> {
        // Resolve only the pinned parent. Do not follow the final symlink:
        // removing a stale link must not be mistaken for removing its target.
        let parent = std::fs::canonicalize(self.directory.path())?;
        Ok((parent, self.path.file_name().unwrap().to_os_string()))
    }
}

pub(crate) fn read_private(path: &Path) -> io::Result<Vec<u8>> {
    use std::io::Read;
    const MAX_STATE_BYTES: u64 = 128 * 1024 * 1024;
    let mut bytes = Vec::new();
    open_private(path, OpenOptions::new().read(true))?
        .take(MAX_STATE_BYTES + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_STATE_BYTES {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "private state exceeds 128 MiB",
        ));
    }
    Ok(bytes)
}

/// Mutable state/staging files must not be symlinks, devices, or hard links.
/// Checking the opened inode (not just the path) avoids check/open races.
pub(crate) fn open_private(path: &Path, options: &mut OpenOptions) -> io::Result<File> {
    open_single_link_regular(path, options, 0o600)
}

/// Staged payloads become installed content on promotion. Their private parent
/// directory protects scratch data; the inode uses normal content permissions.
pub(crate) fn open_content(path: &Path, options: &mut OpenOptions) -> io::Result<File> {
    open_single_link_regular(path, options, 0o666)
}

fn open_single_link_regular(path: &Path, options: &mut OpenOptions, mode: u32) -> io::Result<File> {
    #[cfg(not(unix))]
    let _ = mode;
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        options
            .custom_flags(
                (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32,
            )
            .mode(mode);
        let file = options.open(path)?;
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!(
                    "private file is not a single-link regular file: {}",
                    path.display()
                ),
            ));
        }
        Ok(file)
    }
    #[cfg(not(unix))]
    {
        if std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "private file is a symlink",
            ));
        }
        let file = options.open(path)?;
        if !file.metadata()?.is_file() {
            return Err(io::Error::other("private file is not regular"));
        }
        Ok(file)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_duplicated_descriptor_cannot_keep_a_finished_install_locked() {
        let dir = tempfile::tempdir().unwrap();
        let root = InstallRoot::open(dir.path()).unwrap();
        // Model a concurrent fork inheriting the open file description before
        // exec closes CLOEXEC handles. Closing only our descriptor is not enough.
        let inherited = root._lock.try_clone().unwrap();
        drop(root);
        let next = InstallRoot::open(dir.path());
        assert!(
            next.is_ok(),
            "finished lease remained locked through a duplicate"
        );
        drop(inherited);
    }

    #[test]
    fn open_readonly_creates_nothing_and_reads_existing_state() {
        let dir = tempfile::tempdir().unwrap();
        // No install state yet: None, and the tree stays empty.
        assert!(InstallRoot::open_readonly(dir.path()).unwrap().is_none());
        assert!(std::fs::read_dir(dir.path()).unwrap().next().is_none());
        drop(InstallRoot::open(dir.path()).unwrap());
        // State exists: opens read-only (held lock file, no exclusive lock).
        assert!(InstallRoot::open_readonly(dir.path()).unwrap().is_some());
    }
}
