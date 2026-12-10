//! Core Steam depot value types (omega-owned; no steamroom types on the
//! download hot path — the CM session layer converts at its boundary).

use std::fmt;

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct AppId(pub u32);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct DepotId(pub u32);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct ManifestId(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub struct ChunkId(pub [u8; 20]);

impl fmt::Display for ChunkId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for b in self.0 {
            write!(f, "{b:02x}")?;
        }
        Ok(())
    }
}

/// 32-byte AES-256 depot decryption key.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DepotKey(pub [u8; 32]);

/// Per-file flags bitfield (`ContentManifestPayload.FileMapping.flags`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct DepotFileFlags(pub u32);

impl DepotFileFlags {
    pub const USER_CONFIG: u32 = 0x1;
    pub const VERSIONED_USER_CONFIG: u32 = 0x2;
    pub const ENCRYPTED: u32 = 0x4;
    pub const READ_ONLY: u32 = 0x8;
    pub const HIDDEN: u32 = 0x10;
    pub const EXECUTABLE: u32 = 0x20;
    pub const DIRECTORY: u32 = 0x40;
    pub const CUSTOM_EXECUTABLE: u32 = 0x80;
    pub const INSTALL_SCRIPT: u32 = 0x100;
    pub const SYMLINK: u32 = 0x200;

    pub fn from_bits_retain(bits: u32) -> Self {
        Self(bits)
    }
    pub fn contains(self, flag: u32) -> bool {
        self.0 & flag != 0
    }
    pub fn is_directory(self) -> bool {
        self.contains(Self::DIRECTORY)
    }
    pub fn is_executable(self) -> bool {
        self.contains(Self::EXECUTABLE)
    }
    pub fn is_symlink(self) -> bool {
        self.contains(Self::SYMLINK)
    }
}

pub fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn hex_decode(s: &str) -> Option<Vec<u8>> {
    if !s.len().is_multiple_of(2) {
        return None;
    }
    let mut out = Vec::with_capacity(s.len() / 2);
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let hi = char::from(bytes[i]).to_digit(16)? as u8;
        let lo = char::from(bytes[i + 1]).to_digit(16)? as u8;
        out.push((hi << 4) | lo);
        i += 2;
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn chunk_id_display_is_lower_hex() {
        let mut arr = [0u8; 20];
        arr[0] = 0xab;
        arr[2] = 0xff;
        let id = ChunkId(arr);
        let s = id.to_string();
        assert!(s.starts_with("ab00ff"));
        assert_eq!(s.len(), 40);
    }

    #[test]
    fn hex_roundtrip() {
        assert_eq!(hex_encode(&[0xde, 0xad]), "dead");
        assert_eq!(hex_decode("dead"), Some(vec![0xde, 0xad]));
        assert_eq!(hex_decode("zz"), None);
        assert_eq!(hex_decode("abc"), None);
    }

    #[test]
    fn flags_bits() {
        let f = DepotFileFlags::from_bits_retain(0x40 | 0x20 | 0x200);
        assert!(f.is_directory() && f.is_executable() && f.is_symlink());
    }
}
