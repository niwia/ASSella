//! Depot manifest parsing (protobuf wire format, sections) and filename
//! decryption — omega-owned implementation of the stable Valve manifest
//! format (`content_manifest.proto`, SteamDatabase/Protobufs).
//!
//! Layout: sequence of `[u32 magic LE][u32 section_len LE][protobuf]`
//! sections, terminated by the EndOfManifest magic. Payload sections are
//! `ContentManifestPayload`, metadata sections `ContentManifestMetadata`.
//! V4 manifests use the legacy magics with the same protobuf payloads.

use std::io::Read;

use aes::cipher::block_padding::Pkcs7;
use aes::cipher::BlockModeDecrypt;
use aes::cipher::KeyIvInit;
use aes::Aes256;
use base64::Engine;
use serde::Serialize;

use crate::types::{ChunkId, DepotId, DepotKey, ManifestId};

#[derive(Clone, Debug, Serialize)]
pub struct DepotManifest {
    pub depot_id: Option<DepotId>,
    pub manifest_id: Option<ManifestId>,
    pub creation_time: Option<u32>,
    pub filenames_encrypted: bool,
    pub total_uncompressed_size: Option<u64>,
    pub total_compressed_size: Option<u64>,
    pub files: Vec<ManifestFile>,
}

impl DepotManifest {
    pub fn new(files: Vec<ManifestFile>) -> Self {
        Self {
            depot_id: None,
            manifest_id: None,
            creation_time: None,
            filenames_encrypted: false,
            total_uncompressed_size: None,
            total_compressed_size: None,
            files,
        }
    }

    /// Legacy payload-only manifests omit identity fields. When metadata is
    /// present it must agree with the cache name/request, never silently label
    /// another depot's file list as this depot's deletion authority.
    pub(crate) fn matches_identity(&self, depot: DepotId, manifest: ManifestId) -> bool {
        self.depot_id.is_none_or(|id| id == depot)
            && self.manifest_id.is_none_or(|id| id == manifest)
    }

    pub fn parse(data: &[u8]) -> Result<Self, ManifestError> {
        // Steam's CDN serves manifests ZIP-wrapped (a `.manifest` entry in
        // a PKZip archive); unwrap before section parsing so raw CDN
        // payloads work standalone, not only ASSella-pre-sanitized files.
        if data.starts_with(&[0x50, 0x4B, 0x03, 0x04]) {
            let inner = unzip_manifest(data)?;
            return Self::parse(&inner);
        }
        Self::parse_sections(data)
    }

    fn parse_sections(data: &[u8]) -> Result<Self, ManifestError> {
        let mut payload: Option<Vec<ManifestFile>> = None;
        let mut metadata: Option<RawMetadata> = None;
        let mut is_v5_payload = false;
        let mut signature_seen = false;
        let mut eof_seen = false;
        let mut pos = 0usize;

        while pos + 4 <= data.len() {
            let magic = u32::from_le_bytes(data[pos..pos + 4].try_into().unwrap());
            pos += 4;
            let kind = match magic {
                0x1B81_B817 if payload.is_none() => SectionKind::Payload, // V5 Payload
                0x71F6_17D0 => SectionKind::Payload,                      // V4 Payload
                0x1F4D_B10B | 0x1F48_12BE => SectionKind::Metadata,       // V5 | V4
                0x1B81_B813 | 0x1B81_B817 => SectionKind::Signature,      // V5 | V4 Signature
                0xD64B_F064 | 0x32C4_15AB => {
                    eof_seen = true;
                    break;
                } // EndOfManifest V5 | V4
                _ => {
                    // Unknown section before a Payload is unrecognized/garbage;
                    // after Payload, skip via its bounds-checked length prefix.
                    if payload.is_none() {
                        return Err(ManifestError::Malformed(format!(
                            "unrecognized manifest section magic 0x{magic:08x}"
                        )));
                    }
                    if pos + 4 > data.len() {
                        return Err(ManifestError::Malformed(
                            "truncated unknown manifest section header".into(),
                        ));
                    }
                    let len = u32::from_le_bytes(data[pos..pos + 4].try_into().unwrap()) as usize;
                    pos += 4;
                    if len > data.len() - pos {
                        return Err(ManifestError::Malformed(
                            "truncated unknown manifest section body".into(),
                        ));
                    }
                    pos += len;
                    continue;
                }
            };
            if pos + 4 > data.len() {
                return Err(ManifestError::Malformed(
                    "truncated manifest section header".into(),
                ));
            }
            let len = u32::from_le_bytes(data[pos..pos + 4].try_into().unwrap()) as usize;
            pos += 4;
            if len > data.len() - pos {
                return Err(ManifestError::Malformed(
                    "truncated manifest section body".into(),
                ));
            }
            let section = &data[pos..pos + len];
            pos += len;
            match kind {
                SectionKind::Payload => {
                    if payload.is_some() {
                        return Err(ManifestError::Malformed(
                            "duplicate manifest payload section".into(),
                        ));
                    }
                    let files = parse_payload(section)?;
                    payload = Some(files);
                    is_v5_payload = magic == 0x1B81_B817;
                }
                SectionKind::Metadata => {
                    let m = parse_metadata(section)?;
                    if let Some(existing) = &metadata {
                        if existing.depot_id != m.depot_id
                            || existing.gid_manifest != m.gid_manifest
                        {
                            return Err(ManifestError::Malformed(
                                "conflicting duplicate manifest metadata sections".into(),
                            ));
                        }
                    } else {
                        metadata = Some(m);
                    }
                }
                SectionKind::Signature => {
                    signature_seen = true;
                }
            }
        }

        let files = payload.ok_or(ManifestError::MissingSection)?;
        if !eof_seen {
            if pos < data.len() {
                return Err(ManifestError::Malformed(
                    "truncated trailer or end-of-manifest marker".into(),
                ));
            }
            if metadata.is_some() || signature_seen || is_v5_payload {
                return Err(ManifestError::Malformed(
                    "missing end-of-manifest marker".into(),
                ));
            }
        } else if pos < data.len() {
            return Err(ManifestError::Malformed(
                "unexpected trailing bytes after end-of-manifest marker".into(),
            ));
        }
        let meta = metadata.unwrap_or_default();
        Ok(Self {
            depot_id: meta.depot_id.map(DepotId),
            manifest_id: meta.gid_manifest.map(ManifestId),
            creation_time: meta.creation_time,
            filenames_encrypted: meta.filenames_encrypted.unwrap_or(false),
            total_uncompressed_size: meta.cb_disk_original,
            total_compressed_size: meta.cb_disk_compressed,
            files,
        })
    }

    /// Decrypt base64-encoded encrypted filenames with the depot key.
    pub fn decrypt_filenames(&mut self, key: &DepotKey) -> Result<(), ManifestError> {
        if !self.filenames_encrypted {
            return Ok(());
        }
        for file in &mut self.files {
            if file.filename.is_empty() {
                continue;
            }
            let clean: String = file
                .filename
                .chars()
                .filter(|c| !c.is_whitespace())
                .collect();
            let decoded = base64::engine::general_purpose::STANDARD
                .decode(&clean)
                .map_err(|e| ManifestError::Base64(e.to_string()))?;
            if decoded.len() < 32 {
                return Err(ManifestError::Decrypt("name too short".into()));
            }
            let iv = decrypt_ecb_block(&decoded[..16], &key.0)?;
            let decrypted = decrypt_cbc_pkcs7(&decoded[16..], &key.0, &iv)?;
            let name = decrypted.split(|&b| b == 0).next().unwrap_or(&decrypted);
            file.filename =
                String::from_utf8(name.to_vec()).map_err(|_| ManifestError::InvalidFilename)?;
        }
        self.filenames_encrypted = false;
        Ok(())
    }

    /// Structural sanity for assembled files: chunk lists must tile each
    /// file exactly (sequential, non-overlapping offsets, no gaps, total
    /// equals the file size), a non-empty regular file must have chunks,
    /// and paths must be unique. Without this, gaps/overlaps assemble
    /// silently into zero-filled or garbled files — caught afterwards
    /// only when the file carries a whole-file SHA-1. Directory and
    /// symlink entries are exempt (no chunk payload).
    pub fn validate_structure(&self) -> Result<(), ManifestError> {
        use std::collections::HashSet;
        let mut seen: HashSet<String> = HashSet::new();
        for f in &self.files {
            let norm = f.normalized_path();
            // Collapse leading/repeated `./` so `"./a.bin"` and `"a.bin"`
            // cannot bypass duplicate detection.
            let canon_key: String = norm
                .split('/')
                .filter(|seg| !seg.is_empty() && *seg != ".")
                .collect::<Vec<_>>()
                .join("/");
            if !seen.insert(canon_key) {
                return Err(ManifestError::Malformed(format!(
                    "duplicate file path in manifest: '{norm}'"
                )));
            }
            const FLAG_DIRECTORY: u32 = 0x40;
            const FLAG_SYMLINK: u32 = 0x200;
            if f.flags & FLAG_DIRECTORY != 0
                || f.flags & FLAG_SYMLINK != 0
                || f.link_target.is_some()
            {
                continue;
            }
            if f.size > 0 && f.chunks.is_empty() {
                return Err(ManifestError::Malformed(format!(
                    "file '{norm}' has size {} but no chunks",
                    f.size
                )));
            }
            let mut running: u64 = 0;
            for c in &f.chunks {
                let off = c.offset.unwrap_or(running);
                if off != running {
                    return Err(ManifestError::Malformed(format!(
                        "file '{norm}': chunk offset {off} does not continue at {running} (gap or overlap)"
                    )));
                }
                running = off
                    .checked_add(u64::from(c.uncompressed_size))
                    .ok_or_else(|| {
                        ManifestError::Malformed(format!(
                            "file '{norm}': chunk offsets overflow u64"
                        ))
                    })?;
            }
            if !f.chunks.is_empty() && running != f.size {
                return Err(ManifestError::Malformed(format!(
                    "file '{norm}': chunks cover {running} bytes but manifest size is {}",
                    f.size
                )));
            }
        }
        Ok(())
    }
}

/// Unwrap a CDN ZIP-wrapped manifest: read the first `.manifest` entry
/// (else entry 0), bounded at 128 MiB.
fn unzip_manifest(data: &[u8]) -> Result<Vec<u8>, ManifestError> {
    const MAX_ZIPPED_MANIFEST: u64 = 128 * 1024 * 1024;
    let mut archive = zip::ZipArchive::new(std::io::Cursor::new(data))
        .map_err(|e| ManifestError::Malformed(format!("zip-wrapped manifest: {e}")))?;
    if archive.is_empty() {
        return Err(ManifestError::Malformed(
            "zip-wrapped manifest: empty archive".into(),
        ));
    }
    let mut chosen: Option<usize> = None;
    for i in 0..archive.len() {
        if let Ok(entry) = archive.by_index(i) {
            if entry.name().ends_with(".manifest") {
                chosen = Some(i);
                break;
            }
        }
    }
    let entry = archive
        .by_index(chosen.unwrap_or(0))
        .map_err(|e| ManifestError::Malformed(format!("zip-wrapped manifest: {e}")))?;
    let mut out = Vec::new();
    entry
        .take(MAX_ZIPPED_MANIFEST + 1)
        .read_to_end(&mut out)
        .map_err(|e| ManifestError::Malformed(format!("zip-wrapped manifest read: {e}")))?;
    if out.len() as u64 > MAX_ZIPPED_MANIFEST {
        return Err(ManifestError::Malformed(
            "zip-wrapped manifest entry too large".into(),
        ));
    }
    Ok(out)
}

/// Unwrap a CDN-served manifest payload: ZIP-wrapped payloads
/// (PK\x03\x04) are unwrapped to the inner sectioned bytes; anything else
/// is returned as-is. Saves the canonical unwrapped form to disk.
pub(crate) fn unwrap_cdn_manifest(data: &[u8]) -> Result<Vec<u8>, ManifestError> {
    if data.starts_with(&[0x50, 0x4B, 0x03, 0x04]) {
        unzip_manifest(data)
    } else {
        Ok(data.to_vec())
    }
}

#[derive(Clone, Copy, PartialEq)]
enum SectionKind {
    Payload,
    Metadata,
    Signature,
}

#[derive(Debug, thiserror::Error)]
pub enum ManifestError {
    #[error("manifest missing payload section")]
    MissingSection,
    #[error("invalid manifest magic {0:#010x}")]
    InvalidMagic(u32),
    #[error("malformed protobuf: {0}")]
    Malformed(String),
    #[error("filename decryption failed: {0}")]
    Decrypt(String),
    #[error("invalid utf8 in decrypted filename")]
    InvalidFilename,
    #[error("base64: {0}")]
    Base64(String),
}

#[derive(Clone, Debug, Serialize)]
pub struct ManifestFile {
    /// Original filename (Windows-style `\` separators as stored).
    pub filename: String,
    pub size: u64,
    pub flags: u32,
    pub sha_content: Option<[u8; 20]>,
    pub chunks: Vec<ManifestChunk>,
    pub link_target: Option<String>,
}

impl ManifestFile {
    pub fn new(filename: String, size: u64) -> Self {
        Self {
            filename,
            size,
            flags: 0,
            sha_content: None,
            chunks: Vec::new(),
            link_target: None,
        }
    }

    pub fn normalized_path(&self) -> String {
        self.filename.replace('\\', "/")
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct ManifestChunk {
    pub id: ChunkId,
    pub checksum: u32,
    pub offset: Option<u64>,
    pub compressed_size: Option<u32>,
    pub uncompressed_size: u32,
}

impl ManifestChunk {
    pub fn new(id: ChunkId, checksum: u32, uncompressed_size: u32) -> Self {
        Self {
            id,
            checksum,
            offset: None,
            compressed_size: None,
            uncompressed_size,
        }
    }
}

// --- protobuf wire reader ---------------------------------------------------

struct Reader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }
    fn varint(&mut self) -> Result<u64, ManifestError> {
        let mut value: u64 = 0;
        let mut shift = 0u32;
        loop {
            let byte = *self
                .buf
                .get(self.pos)
                .ok_or_else(|| ManifestError::Malformed("eof in varint".into()))?;
            self.pos += 1;
            value |= ((byte & 0x7F) as u64) << shift;
            if byte & 0x80 == 0 {
                return Ok(value);
            }
            shift += 7;
            if shift >= 64 {
                return Err(ManifestError::Malformed("varint too long".into()));
            }
        }
    }
    fn bytes(&mut self) -> Result<&'a [u8], ManifestError> {
        let len = self.varint()? as usize;
        let end = self
            .pos
            .checked_add(len)
            .filter(|&e| e <= self.buf.len())
            .ok_or_else(|| ManifestError::Malformed("length out of bounds".into()))?;
        let slice = &self.buf[self.pos..end];
        self.pos = end;
        Ok(slice)
    }
    fn fixed32(&mut self) -> Result<u32, ManifestError> {
        let end = self.pos + 4;
        if end > self.buf.len() {
            return Err(ManifestError::Malformed("eof in fixed32".into()));
        }
        let v = u32::from_le_bytes(self.buf[self.pos..end].try_into().unwrap());
        self.pos = end;
        Ok(v)
    }
    fn skip(&mut self, wire: u32) -> Result<(), ManifestError> {
        match wire {
            0 => {
                self.varint()?;
            }
            1 => {
                if self.pos + 8 > self.buf.len() {
                    return Err(ManifestError::Malformed("eof in fixed64".into()));
                }
                self.pos += 8;
            }
            2 => {
                self.bytes()?;
            }
            5 => {
                self.fixed32()?;
            }
            _ => return Err(ManifestError::Malformed(format!("bad wire type {wire}"))),
        }
        Ok(())
    }
    fn tag(&mut self) -> Result<(u32, u32), ManifestError> {
        let v = self.varint()?;
        Ok(((v >> 3) as u32, (v & 7) as u32))
    }
    fn at_end(&self) -> bool {
        self.pos >= self.buf.len()
    }
}

#[derive(Default)]
struct RawMetadata {
    depot_id: Option<u32>,
    gid_manifest: Option<u64>,
    creation_time: Option<u32>,
    filenames_encrypted: Option<bool>,
    cb_disk_original: Option<u64>,
    cb_disk_compressed: Option<u64>,
}

fn parse_metadata(buf: &[u8]) -> Result<RawMetadata, ManifestError> {
    let mut r = Reader::new(buf);
    let mut meta = RawMetadata::default();
    while !r.at_end() {
        let (field, wire) = r.tag()?;
        match (field, wire) {
            (1, 0) => meta.depot_id = Some(r.varint()? as u32),
            (2, 0) => meta.gid_manifest = Some(r.varint()?),
            (3, 0) => meta.creation_time = Some(r.varint()? as u32),
            (4, 0) => meta.filenames_encrypted = Some(r.varint()? != 0),
            (5, 0) => meta.cb_disk_original = Some(r.varint()?),
            (6, 0) => meta.cb_disk_compressed = Some(r.varint()?),
            _ => r.skip(wire)?,
        }
    }
    Ok(meta)
}

fn parse_payload(buf: &[u8]) -> Result<Vec<ManifestFile>, ManifestError> {
    let mut r = Reader::new(buf);
    let mut files = Vec::new();
    while !r.at_end() {
        let (field, wire) = r.tag()?;
        if field == 1 && wire == 2 {
            let mapping = r.bytes()?;
            files.push(parse_file_mapping(mapping)?);
        } else {
            r.skip(wire)?;
        }
    }
    Ok(files)
}

fn parse_file_mapping(buf: &[u8]) -> Result<ManifestFile, ManifestError> {
    let mut r = Reader::new(buf);
    let mut file = ManifestFile::new(String::new(), 0);
    while !r.at_end() {
        let (field, wire) = r.tag()?;
        match (field, wire) {
            (1, 2) => {
                file.filename = String::from_utf8_lossy(r.bytes()?).into_owned();
            }
            (2, 0) => file.size = r.varint()?,
            (3, 0) => file.flags = r.varint()? as u32,
            (5, 2) => {
                let b = r.bytes()?;
                if b.len() == 20 {
                    let mut arr = [0u8; 20];
                    arr.copy_from_slice(b);
                    file.sha_content = Some(arr);
                }
            }
            (6, 2) => {
                let chunk_bytes = r.bytes()?;
                file.chunks.push(parse_chunk(chunk_bytes)?);
            }
            (7, 2) => {
                file.link_target = Some(String::from_utf8_lossy(r.bytes()?).into_owned());
            }
            _ => r.skip(wire)?,
        }
    }
    // Chunks in the protobuf may not be in offset order; the pipeline
    // assembles sequentially, so normalize here (SteamKit behavior).
    file.chunks.sort_by_key(|c| c.offset.unwrap_or(0));
    Ok(file)
}

fn parse_chunk(buf: &[u8]) -> Result<ManifestChunk, ManifestError> {
    let mut r = Reader::new(buf);
    let mut chunk = ManifestChunk::new(ChunkId([0u8; 20]), 0, 0);
    while !r.at_end() {
        let (field, wire) = r.tag()?;
        match (field, wire) {
            (1, 2) => {
                let b = r.bytes()?;
                if b.len() == 20 {
                    let mut arr = [0u8; 20];
                    arr.copy_from_slice(b);
                    chunk.id = ChunkId(arr);
                }
            }
            (2, 5) => chunk.checksum = r.fixed32()?,
            (2, 0) => chunk.checksum = r.varint()? as u32,
            (3, 0) => chunk.offset = Some(r.varint()?),
            (4, 0) => chunk.uncompressed_size = r.varint()? as u32,
            (5, 0) => chunk.compressed_size = Some(r.varint()? as u32),
            _ => r.skip(wire)?,
        }
    }
    Ok(chunk)
}

// --- AES helpers (single-block ECB via CBC with zero IV is exact for one
// block; the chunk container only ever ECB-decrypts the 16-byte IV) -------

fn decrypt_ecb_block(block: &[u8], key: &[u8; 32]) -> Result<Vec<u8>, ManifestError> {
    if block.len() != 16 {
        return Err(ManifestError::Decrypt("iv block must be 16 bytes".into()));
    }
    let cipher = cbc::Decryptor::<Aes256>::new_from_slices(key, &[0u8; 16])
        .map_err(|_| ManifestError::Decrypt("invalid key length".into()))?;
    cipher
        .decrypt_padded_vec::<aes::cipher::block_padding::NoPadding>(block)
        .map_err(|_| ManifestError::Decrypt("ecb decrypt failed".into()))
}

fn decrypt_cbc_pkcs7(data: &[u8], key: &[u8; 32], iv: &[u8]) -> Result<Vec<u8>, ManifestError> {
    let cipher = cbc::Decryptor::<Aes256>::new_from_slices(key, iv)
        .map_err(|_| ManifestError::Decrypt("invalid key/iv length".into()))?;
    cipher
        .decrypt_padded_vec::<Pkcs7>(data)
        .map_err(|_| ManifestError::Decrypt("cbc decrypt/padding failed".into()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn varint(out: &mut Vec<u8>, mut v: u64) {
        loop {
            if v < 0x80 {
                out.push(v as u8);
                break;
            }
            out.push((v as u8 & 0x7F) | 0x80);
            v >>= 7;
        }
    }
    fn tag(out: &mut Vec<u8>, field: u32, wire: u32) {
        varint(out, ((field << 3) | wire) as u64);
    }
    fn len_field(out: &mut Vec<u8>, field: u32, payload: &[u8]) {
        tag(out, field, 2);
        varint(out, payload.len() as u64);
        out.extend_from_slice(payload);
    }
    fn varint_field(out: &mut Vec<u8>, field: u32, v: u64) {
        tag(out, field, 0);
        varint(out, v);
    }
    fn fixed32_field(out: &mut Vec<u8>, field: u32, v: u32) {
        tag(out, field, 5);
        out.extend_from_slice(&v.to_le_bytes());
    }

    fn synthetic_manifest() -> Vec<u8> {
        let mut chunk = Vec::new();
        len_field(&mut chunk, 1, &[7u8; 20]);
        fixed32_field(&mut chunk, 2, 0x1122_3344);
        varint_field(&mut chunk, 3, 0);
        varint_field(&mut chunk, 4, 100);
        varint_field(&mut chunk, 5, 42);
        let mut mapping = Vec::new();
        len_field(&mut mapping, 1, b"bin\\game.exe");
        varint_field(&mut mapping, 2, 100);
        varint_field(&mut mapping, 3, 0x20);
        len_field(&mut mapping, 5, &[9u8; 20]);
        len_field(&mut mapping, 6, &chunk);
        let mut payload = Vec::new();
        len_field(&mut payload, 1, &mapping);
        let mut metadata = Vec::new();
        varint_field(&mut metadata, 1, 481);
        varint_field(&mut metadata, 2, 3183503801510301321);
        varint_field(&mut metadata, 5, 100);
        varint_field(&mut metadata, 6, 42);
        let mut out = Vec::new();
        for (magic, section) in [(0x1B81_B817u32, &payload), (0x1F4D_B10Bu32, &metadata)] {
            out.extend_from_slice(&magic.to_le_bytes());
            out.extend_from_slice(&(section.len() as u32).to_le_bytes());
            out.extend_from_slice(section);
        }
        out.extend_from_slice(&0xD64B_F064u32.to_le_bytes());
        out
    }

    #[test]
    fn parses_synthetic_manifest() {
        let m = DepotManifest::parse(&synthetic_manifest()).unwrap();
        assert_eq!(m.depot_id.map(|d| d.0), Some(481));
        assert_eq!(m.manifest_id.map(|d| d.0), Some(3183503801510301321));
        assert_eq!(m.total_uncompressed_size, Some(100));
        assert_eq!(m.files.len(), 1);
        let f = &m.files[0];
        assert_eq!(f.normalized_path(), "bin/game.exe");
        assert_eq!(f.flags, 0x20);
        assert_eq!(f.sha_content, Some([9u8; 20]));
        assert_eq!(f.chunks.len(), 1);
        assert_eq!(f.chunks[0].id, ChunkId([7u8; 20]));
        assert_eq!(f.chunks[0].checksum, 0x1122_3344);
        assert_eq!(f.chunks[0].compressed_size, Some(42));
    }

    #[test]
    fn rejects_garbage() {
        assert!(DepotManifest::parse(b"not a manifest at all").is_err());
        assert!(DepotManifest::parse(&[]).is_err());
    }

    #[test]
    fn decrypts_encrypted_filenames() {
        use aes::cipher::{BlockModeEncrypt, KeyIvInit};
        use base64::Engine as _;
        let key_arr = [0x5Au8; 32];
        let key = DepotKey(key_arr);
        // Encrypt "dir\\file.txt" the way Steam does: ECB(IV)||CBC(name+pad).
        let iv = [3u8; 16];
        let mut plain = b"dir\\file.txt".to_vec();
        plain.push(0);
        let enc_iv = cbc::Encryptor::<Aes256>::new_from_slices(&key_arr, &[0u8; 16])
            .unwrap()
            .encrypt_padded_vec::<aes::cipher::block_padding::NoPadding>(&iv);
        let enc_name = cbc::Encryptor::<Aes256>::new_from_slices(&key_arr, &iv)
            .unwrap()
            .encrypt_padded_vec::<Pkcs7>(&plain);
        let mut blob = enc_iv;
        blob.extend_from_slice(&enc_name);
        let encoded = base64::engine::general_purpose::STANDARD.encode(&blob);

        let mut m = DepotManifest::new(vec![ManifestFile::new(encoded, 0)]);
        m.filenames_encrypted = true;
        m.decrypt_filenames(&key).unwrap();
        assert_eq!(m.files[0].filename, "dir\\file.txt");
        assert!(!m.filenames_encrypted);
    }

    #[test]
    fn parses_zip_wrapped_manifest() {
        // Steam's CDN serves manifests as a ZIP archive containing the
        // sectioned binary; parse() must unwrap it.
        let raw = synthetic_manifest();
        let mut cursor = std::io::Cursor::new(Vec::new());
        {
            let mut zw = zip::ZipWriter::new(&mut cursor);
            let opts = zip::write::SimpleFileOptions::default();
            zw.start_file("481_3183503801510301321.manifest", opts)
                .unwrap();
            std::io::Write::write_all(&mut zw, &raw).unwrap();
            zw.finish().unwrap();
        }
        let m = DepotManifest::parse(&cursor.into_inner()).unwrap();
        assert_eq!(m.files.len(), 1);
        assert_eq!(m.files[0].filename, "bin\\game.exe");
    }

    fn chunk(offset: Option<u64>, size: u32) -> ManifestChunk {
        let mut c = ManifestChunk::new(ChunkId([7u8; 20]), 0x1122_3344, size);
        c.offset = offset;
        c
    }

    #[test]
    fn validate_structure_tiles_files_exactly() {
        // Sequential explicit offsets covering the file: OK.
        let mut f = ManifestFile::new("a.bin".into(), 100);
        f.chunks = vec![chunk(Some(0), 40), chunk(Some(40), 60)];
        let m = DepotManifest::new(vec![f]);
        assert!(m.validate_structure().is_ok());

        // Offsetless chunks are sequential by construction: OK.
        let mut f = ManifestFile::new("a.bin".into(), 100);
        f.chunks = vec![chunk(None, 40), chunk(None, 60)];
        let m = DepotManifest::new(vec![f]);
        assert!(m.validate_structure().is_ok());

        // Gap between chunks: rejected.
        let mut f = ManifestFile::new("a.bin".into(), 100);
        f.chunks = vec![chunk(Some(0), 40), chunk(Some(50), 50)];
        let m = DepotManifest::new(vec![f]);
        assert!(m.validate_structure().is_err());

        // Chunks undershoot the declared size: rejected.
        let mut f = ManifestFile::new("a.bin".into(), 100);
        f.chunks = vec![chunk(Some(0), 40)];
        let m = DepotManifest::new(vec![f]);
        assert!(m.validate_structure().is_err());

        // Non-empty regular file with no chunks: rejected.
        let m = DepotManifest::new(vec![ManifestFile::new("a.bin".into(), 10)]);
        assert!(m.validate_structure().is_err());

        // Duplicate paths: rejected.
        let mut f = ManifestFile::new("a.bin".into(), 4);
        f.chunks = vec![chunk(None, 4)];
        let m = DepotManifest::new(vec![f.clone(), f]);
        assert!(m.validate_structure().is_err());

        // Symlink entries are exempt from chunk tiling.
        let mut f = ManifestFile::new("link".into(), 0);
        f.flags = 0x200;
        f.link_target = Some("a.bin".into());
        let m = DepotManifest::new(vec![f]);
        assert!(m.validate_structure().is_ok());
    }
}
