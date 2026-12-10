//! Append-only, CRC-framed binary journal.
//!
//! Design decisions (see SPIKE.md):
//! - Pure Rust, no SQLite/redb: a chunk/event journal is sequential,
//!   single-writer, append-only — a framed log is the natural fit and keeps
//!   the musl/static story free of extra C dependencies.
//! - Frame format: `[u32 payload_len LE][u32 crc32_ieee(payload)][payload]`
//!   where payload is the JSON encoding of a [`Record`].
//! - Crash safety: writes are buffered and synced in batches; on replay a
//!   torn/corrupt trailing frame (short read or CRC mismatch) terminates the
//!   replay instead of failing it — everything before it is trustworthy.
//! - Compaction is a job-boundary concern: callers may snapshot/rewrite the
//!   journal between jobs; v1 simply appends per job into per-job files when
//!   the worker is invoked per job.

use std::fs::{File, OpenOptions};
use std::io::{self, BufWriter, Read, Write};
use std::path::Path;

use serde::{Deserialize, Serialize};

/// One journal record. Kept deliberately flat/forward-compatible: unknown
/// fields are ignored on replay, unknown kinds are preserved as-is.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
pub struct Record {
    pub kind: String,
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
    pub message: Option<String>,
}

impl Record {
    pub fn new(kind: &str) -> Self {
        Self {
            kind: kind.to_owned(),
            job_id: None,
            depot_id: None,
            manifest_id: None,
            name: None,
            bytes: None,
            message: None,
        }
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
    pub fn file_completed(depot_id: u32, manifest_id: u64, name: &str) -> Self {
        let mut r = Self::new("file_completed");
        r.depot_id = Some(depot_id);
        r.manifest_id = Some(manifest_id);
        r.name = Some(name.to_owned());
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

/// IEEE CRC-32 (reflected, polynomial 0xEDB88320), table-free bitwise
/// implementation — journal payloads are small and this avoids any extra
/// dependency. Verified against the standard "123456789" vector in tests.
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
/// to flush + fsync (callers batch this, e.g. every N records).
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
        let file = OpenOptions::new().create(true).append(true).open(path)?;
        Ok(Self {
            inner: BufWriter::new(file),
            since_sync: 0,
            sync_every: 64,
        })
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
/// Returns the valid records and the byte length of the valid prefix
/// (callers may truncate a torn tail to that length before appending).
pub fn replay(path: &Path) -> io::Result<(Vec<Record>, u64)> {
    let mut data = Vec::new();
    match File::open(path) {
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
            break; // torn tail
        }
        let payload = &data[pos + 8..pos + 8 + len];
        if crc32_ieee(payload) != crc {
            break; // corrupt frame: stop, distrust everything after
        }
        match serde_json::from_slice::<Record>(payload) {
            Ok(rec) => records.push(rec),
            Err(_) => break,
        }
        pos += 8 + len;
    }
    Ok((records, pos as u64))
}

/// Extract files already completed in an *incomplete* prior run for
/// `(depot_id, manifest_id)`. If the most recent `depot_started` for that
/// depot has a matching `depot_completed` (or different `manifest_id`), returns
/// an empty set so a completed/different run doesn't skip verification.
pub fn incomplete_completed_files(
    records: &[Record],
    depot_id: u32,
    manifest_id: u64,
) -> std::collections::HashSet<String> {
    let mut active = false;
    let mut files = std::collections::HashSet::new();
    for rec in records {
        if rec.depot_id != Some(depot_id) {
            continue;
        }
        match rec.kind.as_str() {
            "depot_started" => {
                files.clear();
                active = rec.manifest_id == Some(manifest_id);
            }
            "file_completed" if active => {
                if rec.manifest_id.is_none() || rec.manifest_id == Some(manifest_id) {
                    if let Some(name) = &rec.name {
                        files.insert(name.clone());
                    }
                }
            }
            "depot_completed" if rec.manifest_id == Some(manifest_id) => {
                files.clear();
                active = false;
            }
            _ => {}
        }
    }
    files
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
            w.write_record(&Record::file_completed(481, 3183503801510301321, "a.txt"))
                .unwrap();
            w.sync().unwrap();
        }
        let (records, valid_len) = replay(&path).unwrap();
        assert_eq!(records.len(), 3);
        assert_eq!(records[1].depot_id, Some(481));
        assert_eq!(records[2].name.as_deref(), Some("a.txt"));

        // Append a torn frame (truncated payload): replay must stop cleanly.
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
    fn missing_file_replays_empty() {
        let (records, len) = replay(Path::new("/nonexistent/omega/journal.log")).unwrap();
        assert!(records.is_empty());
        assert_eq!(len, 0);
    }
}
