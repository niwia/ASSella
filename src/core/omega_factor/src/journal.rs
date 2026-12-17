//! Append-only, CRC-framed binary journal.
//!
//! Design decisions (see SPIKE.md):
//! - Pure Rust, no SQLite/redb: single-writer append-only log keeps static
//!   musl builds free of C dependencies.
//! - Frame format: `[u32 payload_len LE][u32 crc32_ieee(payload)][payload]`
//!   where payload is the JSON encoding of a [`Record`].
//! - Crash safety: torn/corrupt trailing frames stop replay cleanly, and
//!   opening a writer truncates any torn tail first (otherwise new records
//!   would be appended behind garbage and become invisible to replay).
//! - Schema: a `journal_header` record with `schema_version` is written to
//!   fresh journals; replay skips it. Journals predating the header are
//!   implicitly schema 1.
//! - Compaction: on clean job completion (`report.success()`), the log is
//!   rewritten atomically keeping only the latest active install records so it
//!   never grows unboundedly while preserving `(size, mtime_ns)` rerun hints.

use std::collections::{HashMap, HashSet};
use std::fs::{File, OpenOptions};
use std::io::{self, BufWriter, Read, Write};
use std::path::Path;

use serde::{Deserialize, Serialize};

/// Current on-disk journal schema. Bump (with a migration in `replay`
/// consumers) before changing record semantics incompatibly.
pub const SCHEMA_VERSION: u32 = 1;

/// One journal record. Kept deliberately flat/forward-compatible: unknown
/// fields are ignored on replay, unknown kinds are preserved as-is.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Record {
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schema_version: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub job_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub depot_id: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub manifest_id: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bytes: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mtime_ns: Option<u128>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

impl Record {
    pub fn new(kind: &str) -> Self {
        Self {
            kind: kind.to_owned(),
            schema_version: None,
            job_id: None,
            depot_id: None,
            manifest_id: None,
            name: None,
            bytes: None,
            mtime_ns: None,
            message: None,
        }
    }
    /// Schema header written at the start of every fresh journal.
    pub fn header() -> Self {
        let mut r = Self::new("journal_header");
        r.schema_version = Some(SCHEMA_VERSION);
        r
    }
    pub fn job_started(job_id: &str, depots: usize) -> Self {
        let mut r = Self::new("job_started");
        r.job_id = Some(job_id.to_owned());
        r.bytes = Some(depots as u64);
        r
    }
    pub fn depot_started(depot_id: u32, manifest_id: u64) -> Self {
        let mut r = Self::new("depot_started");
        r.depot_id = Some(depot_id);
        r.manifest_id = Some(manifest_id);
        r
    }
    pub fn file_completed(
        depot_id: u32,
        manifest_id: u64,
        name: &str,
        bytes: u64,
        mtime_ns: Option<u128>,
    ) -> Self {
        let mut r = Self::new("file_completed");
        r.depot_id = Some(depot_id);
        r.manifest_id = Some(manifest_id);
        r.name = Some(name.to_owned());
        r.bytes = Some(bytes);
        r.mtime_ns = mtime_ns;
        r
    }
    pub fn depot_completed(depot_id: u32, manifest_id: u64, bytes: u64) -> Self {
        let mut r = Self::new("depot_completed");
        r.depot_id = Some(depot_id);
        r.manifest_id = Some(manifest_id);
        r.bytes = Some(bytes);
        r
    }
    pub fn depot_failed(depot_id: u32, message: &str) -> Self {
        let mut r = Self::new("depot_failed");
        r.depot_id = Some(depot_id);
        r.message = Some(message.to_owned());
        r
    }
    pub fn job_finished(job_id: &str, success: bool) -> Self {
        let mut r = Self::new(if success {
            "job_finished"
        } else {
            "job_failed"
        });
        r.job_id = Some(job_id.to_owned());
        r
    }
}

/// IEEE CRC-32 (reflected, polynomial 0xEDB88320).
pub fn crc32_ieee(data: &[u8]) -> u32 {
    let mut crc: u32 = 0xFFFF_FFFF;
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

/// Append-only journal writer. Records are buffered; call [`Self::sync`]
/// to flush + fsync.
pub struct JournalWriter {
    inner: BufWriter<File>,
    since_sync: usize,
    sync_every: usize,
}

impl JournalWriter {
    pub fn create(path: &Path) -> io::Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        // Truncate a torn/corrupt tail BEFORE appending: replay stops at
        // the first bad frame, so anything appended behind garbage would
        // never be read back (and a later compaction would drop it).
        let valid_len = replay(path).map(|(_, len)| len)?;
        let file =
            crate::install_root::open_private(path, OpenOptions::new().create(true).append(true))?;
        if valid_len < file.metadata()?.len() {
            file.set_len(valid_len)?;
        }
        let mut writer = Self {
            inner: BufWriter::new(file),
            since_sync: 0,
            sync_every: 64,
        };
        if valid_len == 0 {
            writer.write_record(&Record::header())?;
        }
        Ok(writer)
    }

    pub fn set_sync_every(&mut self, n: usize) {
        self.sync_every = n.max(1);
    }

    pub fn write_record(&mut self, record: &Record) -> io::Result<()> {
        let payload = serde_json::to_vec(record).map_err(io::Error::other)?;
        self.inner
            .write_all(&(payload.len() as u32).to_le_bytes())?;
        self.inner.write_all(&crc32_ieee(&payload).to_le_bytes())?;
        self.inner.write_all(&payload)?;
        self.since_sync += 1;
        if self.since_sync >= self.sync_every {
            self.sync()?;
        }
        Ok(())
    }

    pub fn sync(&mut self) -> io::Result<()> {
        self.inner.flush()?;
        self.inner.get_ref().sync_data()?;
        self.since_sync = 0;
        Ok(())
    }
}

/// Replay a journal file, stopping at the first incomplete/corrupt frame.
pub fn replay(path: &Path) -> io::Result<(Vec<Record>, u64)> {
    let mut data = Vec::new();
    match crate::install_root::open_private(path, OpenOptions::new().read(true)) {
        Ok(mut f) => {
            f.read_to_end(&mut data)?;
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok((Vec::new(), 0)),
        Err(e) => return Err(e),
    }
    let mut records = Vec::new();
    let mut pos = 0usize;
    while pos + 8 <= data.len() {
        let len = u32::from_le_bytes(data[pos..pos + 4].try_into().unwrap()) as usize;
        let crc = u32::from_le_bytes(data[pos + 4..pos + 8].try_into().unwrap());
        if len == 0 || pos + 8 + len > data.len() {
            break;
        }
        let payload = &data[pos + 8..pos + 8 + len];
        if crc32_ieee(payload) != crc {
            break;
        }
        match serde_json::from_slice::<Record>(payload) {
            // Header records frame the file; they are not data records.
            Ok(rec) if rec.kind != "journal_header" => records.push(rec),
            Ok(_) => {}
            Err(_) => break,
        }
        pos += 8 + len;
    }
    Ok((records, pos as u64))
}

/// Extract files completed during incomplete prior runs for `(depot_id, manifest_id)`.
/// Accumulates across consecutive interrupted attempts for the same `manifest_id`
/// (e.g., run-1 + run-2 before run-3), clearing only when a `depot_completed` or
/// a different `manifest_id` is encountered.
pub fn incomplete_completed_files(
    records: &[Record],
    depot_id: u32,
    manifest_id: u64,
) -> HashSet<String> {
    let mut active = false;
    let mut files = HashSet::new();
    for rec in records {
        if rec.depot_id != Some(depot_id) {
            continue;
        }
        match rec.kind.as_str() {
            "depot_started" => {
                if rec.manifest_id == Some(manifest_id) {
                    active = true;
                } else {
                    files.clear();
                    active = false;
                }
            }
            "file_completed" if active => {
                if rec.manifest_id.is_none() || rec.manifest_id == Some(manifest_id) {
                    if let Some(name) = &rec.name {
                        files.insert(name.clone());
                    }
                }
            }
            "depot_completed" => {
                files.clear();
                active = false;
            }
            _ => {}
        }
    }
    files
}

/// Extract `(size, mtime_ns)` for files recorded as completed for
/// `(depot_id, manifest_id)` in the latest installed/in-progress run so non-`-validate`
/// reruns can skip full-file SHA-1 reads when both size and mtime match.
pub fn file_stat_hints(
    records: &[Record],
    depot_id: u32,
    manifest_id: u64,
) -> HashMap<String, (u64, u128)> {
    let mut active_manifest: Option<u64> = None;
    let mut hints = HashMap::new();
    for rec in records {
        if rec.depot_id != Some(depot_id) {
            continue;
        }
        match rec.kind.as_str() {
            "depot_started" => {
                if active_manifest != rec.manifest_id {
                    hints.clear();
                    active_manifest = rec.manifest_id;
                }
            }
            "file_completed" if active_manifest == Some(manifest_id) => {
                if let (Some(name), Some(bytes), Some(mtime)) = (&rec.name, rec.bytes, rec.mtime_ns)
                {
                    hints.insert(name.clone(), (bytes, mtime));
                }
            }
            _ => {}
        }
    }
    hints
}

/// Compact the journal atomically on a clean job finish, keeping only the
/// latest active state per depot (so file size stays bounded to O(current files)
/// while preserving `(size, mtime_ns)` rerun hints).
pub fn compact_journal(path: &Path, active_records: &[Record]) -> io::Result<()> {
    let tmp = path.with_extension("log.tmp");
    match std::fs::remove_file(&tmp) {
        Ok(()) => {}
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(e),
    }
    {
        let mut w = JournalWriter::create(&tmp)?;
        w.set_sync_every(usize::MAX);
        for rec in active_records {
            w.write_record(rec)?;
        }
        w.sync()?;
    }
    std::fs::rename(&tmp, path)?;
    if let Some(parent) = path.parent() {
        File::open(parent)?.sync_all()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crc32_known_vector() {
        assert_eq!(crc32_ieee(b"123456789"), 0xCBF4_3926);
        assert_eq!(crc32_ieee(b""), 0);
    }

    #[test]
    fn roundtrip_and_torn_tail() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::job_started("job-1", 2)).unwrap();
            w.write_record(&Record::depot_started(481, 3183503801510301321))
                .unwrap();
            w.write_record(&Record::file_completed(
                481,
                3183503801510301321,
                "a.txt",
                123,
                Some(999),
            ))
            .unwrap();
            w.sync().unwrap();
        }
        let (records, valid_len) = replay(&path).unwrap();
        assert_eq!(records.len(), 3);
        assert_eq!(records[1].depot_id, Some(481));
        assert_eq!(records[2].mtime_ns, Some(999));

        {
            let mut f = OpenOptions::new().append(true).open(&path).unwrap();
            f.write_all(&100u32.to_le_bytes()).unwrap();
            f.write_all(&0u32.to_le_bytes()).unwrap();
            f.write_all(b"short").unwrap();
        }
        let (records2, valid_len2) = replay(&path).unwrap();
        assert_eq!(records2.len(), 3);
        assert_eq!(valid_len2, valid_len);
    }

    #[test]
    fn reopen_truncates_torn_tail_so_new_records_stay_visible() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("journal.log");
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::job_started("job-1", 1)).unwrap();
            w.sync().unwrap();
        }
        // Simulate a crash mid-write: garbage tail appended externally.
        {
            let mut f = OpenOptions::new().append(true).open(&path).unwrap();
            f.write_all(&100u32.to_le_bytes()).unwrap();
            f.write_all(&0u32.to_le_bytes()).unwrap();
            f.write_all(b"garbage-partial-frame").unwrap();
        }
        // Reopening must truncate the garbage before appending, otherwise
        // the next record lands behind it and replay never reaches it.
        {
            let mut w = JournalWriter::create(&path).unwrap();
            w.write_record(&Record::file_completed(481, 100, "x.bin", 5, Some(7)))
                .unwrap();
            w.sync().unwrap();
        }
        let (records, valid_len) = replay(&path).unwrap();
        assert_eq!(
            records.len(),
            2,
            "post-crash record must survive: {records:?}"
        );
        assert_eq!(records[1].name.as_deref(), Some("x.bin"));
        assert_eq!(
            valid_len as usize,
            std::fs::metadata(&path).unwrap().len() as usize
        );
    }

    #[test]
    fn multi_resume_accumulates_same_manifest() {
        let records = vec![
            Record::depot_started(481, 100),
            Record::file_completed(481, 100, "a.bin", 10, Some(1)),
            Record::depot_started(481, 100),
            Record::file_completed(481, 100, "b.bin", 20, Some(2)),
        ];
        let skip = incomplete_completed_files(&records, 481, 100);
        assert!(skip.contains("a.bin"));
        assert!(skip.contains("b.bin"));

        let hints = file_stat_hints(&records, 481, 100);
        assert_eq!(hints.get("a.bin"), Some(&(10, 1)));
        assert_eq!(hints.get("b.bin"), Some(&(20, 2)));
    }

    #[test]
    fn missing_file_replays_empty() {
        let (records, len) = replay(Path::new("/nonexistent/omega/journal.log")).unwrap();
        assert!(records.is_empty());
        assert_eq!(len, 0);
    }
}
