//! Depot chunk processing: AES-256 decrypt (ECB IV + CBC payload) then
//! decompress (Valve zstd / Valve LZMA / raw LZMA / PKZip / stored),
//! verifying uncompressed size and Steam's zero-seeded Adler-32.
//! Omega-owned port of the format semantics (see SPIKE.md).

use std::io::Read;

use aes::cipher::block_padding::Pkcs7;
use aes::cipher::BlockModeDecrypt;
use aes::cipher::KeyIvInit;
use aes::Aes256;

use crate::types::DepotKey;

/// Steam's non-standard Adler-32 (zero seed: a=0, b=0 initial).
pub fn steam_adler32(data: &[u8]) -> u32 {
    const MOD: u64 = 65521;
    let mut a: u64 = 0;
    let mut b: u64 = 0;
    // Blockwise accumulation bounds u64 growth between reductions.
    for block in data.chunks(5552) {
        for &byte in block {
            a += byte as u64;
            b += a;
        }
        a %= MOD;
        b %= MOD;
    }
    ((b as u32) << 16) | (a as u32)
}

#[derive(Copy, Clone, Debug, Eq, PartialEq)]
pub enum ChunkCompression {
    VZstd,
    VZlzma,
    Lzma,
    Zip,
    None,
}

impl ChunkCompression {
    pub fn detect(data: &[u8]) -> Self {
        if data.len() < 2 {
            return Self::None;
        }
        match &data[..2] {
            [0x56, 0x53] => Self::VZstd,  // "VS" (VSZa header)
            [0x56, 0x5A] => Self::VZlzma, // "VZ" (VZa header)
            [0x5D, _] => Self::Lzma,
            [0x50, 0x4B] => Self::Zip, // "PK"
            _ => Self::None,
        }
    }
}

/// Ceiling on a chunk's claimed uncompressed size. Real Steam chunks are
/// ~1 MiB; 64 MiB is generous headroom that stops a crafted manifest +
/// frame pair from forcing multi-gigabyte allocations before validation.
pub const MAX_CHUNK_UNCOMPRESSED_BYTES: u32 = 64 * 1024 * 1024;

#[derive(Debug, thiserror::Error)]
pub enum ChunkError {
    #[error("chunk data too short")]
    TooShort,
    #[error("chunk claims {size} uncompressed bytes, exceeding the {MAX_CHUNK_UNCOMPRESSED_BYTES}-byte ceiling")]
    Oversized { size: u32 },
    #[error("size mismatch: expected {expected}, got {actual}")]
    SizeMismatch { expected: u32, actual: u32 },
    #[error("checksum mismatch: expected {expected:#010x}, got {actual:#010x}")]
    ChecksumMismatch { expected: u32, actual: u32 },
    #[error("empty archive")]
    EmptyArchive,
    #[error("crypto: {0}")]
    Crypto(String),
    #[error("io: {0}")]
    Io(#[from] std::io::Error),
    #[error("zip: {0}")]
    Zip(String),
}

/// Decrypt and decompress a raw depot chunk, verifying size + checksum.
/// Wire format: `ECB(IV, 16 bytes) || CBC(compressed_payload)`.
pub fn process_chunk(
    data: &[u8],
    depot_key: &DepotKey,
    expected_size: u32,
    expected_checksum: u32,
) -> Result<Vec<u8>, ChunkError> {
    if data.len() < 32 {
        return Err(ChunkError::TooShort);
    }
    if expected_size > MAX_CHUNK_UNCOMPRESSED_BYTES {
        return Err(ChunkError::Oversized {
            size: expected_size,
        });
    }
    let iv = decrypt_ecb_block(&data[..16], &depot_key.0)?;
    let decrypted = decrypt_cbc(&data[16..], &depot_key.0, &iv)?;
    let decompressed = decompress(&decrypted, expected_size)?;
    if decompressed.len() != expected_size as usize {
        return Err(ChunkError::SizeMismatch {
            expected: expected_size,
            actual: decompressed.len() as u32,
        });
    }
    let checksum = steam_adler32(&decompressed);
    if checksum != expected_checksum {
        return Err(ChunkError::ChecksumMismatch {
            expected: expected_checksum,
            actual: checksum,
        });
    }
    Ok(decompressed)
}

fn decrypt_ecb_block(block: &[u8], key: &[u8; 32]) -> Result<Vec<u8>, ChunkError> {
    // Single-block CBC decryption with a zero IV is exactly ECB decryption.
    let cipher = cbc::Decryptor::<Aes256>::new_from_slices(key, &[0u8; 16])
        .map_err(|_| ChunkError::Crypto("invalid key length".into()))?;
    cipher
        .decrypt_padded_vec::<aes::cipher::block_padding::NoPadding>(block)
        .map_err(|_| ChunkError::Crypto("ecb decrypt failed".into()))
}

fn decrypt_cbc(data: &[u8], key: &[u8; 32], iv: &[u8]) -> Result<Vec<u8>, ChunkError> {
    let cipher = cbc::Decryptor::<Aes256>::new_from_slices(key, iv)
        .map_err(|_| ChunkError::Crypto("invalid key/iv length".into()))?;
    cipher
        .decrypt_padded_vec::<Pkcs7>(data)
        .map_err(|_| ChunkError::Crypto("cbc decrypt/padding failed".into()))
}

fn decompress(data: &[u8], expected_size: u32) -> Result<Vec<u8>, ChunkError> {
    match ChunkCompression::detect(data) {
        ChunkCompression::VZstd => {
            // "VSZa"(4) + CRC32(4) + zstd_data(N) + CRC32(4) + orig_size(8) + "zsv"(3)
            const HEADER: usize = 8;
            const FOOTER: usize = 4 + 8 + 3;
            if data.len() < HEADER + FOOTER {
                return Err(ChunkError::TooShort);
            }
            let compressed = &data[HEADER..data.len() - FOOTER];
            let output = zstd::bulk::decompress(compressed, expected_size as usize)
                .map_err(|e| ChunkError::Io(std::io::Error::other(e)))?;
            Ok(output)
        }
        ChunkCompression::VZlzma => {
            // "VZa"(3) + CRC32(4) + LZMA_props(5) + LZMA_data(N) + CRC32(4) + orig_size(4) + "zv"(2)
            const HEADER: usize = 3 + 4;
            const PROPS: usize = 5;
            const FOOTER: usize = 4 + 4 + 2;
            if data.len() < HEADER + PROPS + FOOTER {
                return Err(ChunkError::TooShort);
            }
            let props = &data[HEADER..HEADER + PROPS];
            let lzma_data = &data[HEADER + PROPS..data.len() - FOOTER];
            // Standard LZMA stream: props(5) + uncompressed_size(8 LE) + data
            let mut stream = Vec::with_capacity(13 + lzma_data.len());
            stream.extend_from_slice(props);
            stream.extend_from_slice(&(expected_size as u64).to_le_bytes());
            stream.extend_from_slice(lzma_data);
            let mut output = BoundedWriter::new(expected_size as usize);
            lzma_rs::lzma_decompress(&mut std::io::Cursor::new(&stream), &mut output).map_err(
                |e| {
                    output
                        .size_err(expected_size)
                        .unwrap_or_else(|| ChunkError::Io(std::io::Error::other(e)))
                },
            )?;
            Ok(output.into_vec())
        }
        ChunkCompression::Lzma => {
            let mut output = BoundedWriter::new(expected_size as usize);
            lzma_rs::lzma_decompress(&mut std::io::Cursor::new(data), &mut output).map_err(
                |e| {
                    output
                        .size_err(expected_size)
                        .unwrap_or_else(|| ChunkError::Io(std::io::Error::other(e)))
                },
            )?;
            Ok(output.into_vec())
        }
        ChunkCompression::Zip => {
            let cursor = std::io::Cursor::new(data);
            let mut archive =
                zip::ZipArchive::new(cursor).map_err(|e| ChunkError::Zip(e.to_string()))?;
            if archive.is_empty() {
                return Err(ChunkError::EmptyArchive);
            }
            let file = archive
                .by_index(0)
                .map_err(|e| ChunkError::Zip(e.to_string()))?;
            let mut output = Vec::with_capacity((expected_size as usize).min(1024 * 1024));
            let cap = u64::from(expected_size).saturating_add(1);
            file.take(cap).read_to_end(&mut output)?;
            if output.len() > expected_size as usize {
                return Err(ChunkError::SizeMismatch {
                    expected: expected_size,
                    actual: u32::try_from(output.len()).unwrap_or(u32::MAX),
                });
            }
            Ok(output)
        }
        ChunkCompression::None => Ok(data.to_vec()),
    }
}

/// Sink that halts decompression immediately if output exceeds `limit` bytes,
/// avoiding multi-gigabyte allocations on malformed/corrupt LZMA payloads.
struct BoundedWriter {
    buf: Vec<u8>,
    limit: usize,
    overflowed: bool,
}

impl BoundedWriter {
    fn new(limit: usize) -> Self {
        Self {
            buf: Vec::with_capacity(limit.min(1024 * 1024)),
            limit,
            overflowed: false,
        }
    }

    fn into_vec(self) -> Vec<u8> {
        self.buf
    }

    fn size_err(&self, expected: u32) -> Option<ChunkError> {
        if self.overflowed {
            Some(ChunkError::SizeMismatch {
                expected,
                actual: expected.saturating_add(1),
            })
        } else {
            None
        }
    }
}

impl std::io::Write for BoundedWriter {
    fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
        if self.buf.len().saturating_add(data.len()) > self.limit {
            self.overflowed = true;
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "decompressed chunk exceeds expected size",
            ));
        }
        self.buf.extend_from_slice(data);
        Ok(data.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes::cipher::BlockModeEncrypt;

    #[test]
    fn steam_adler32_known_values() {
        assert_eq!(steam_adler32(b"hello"), 0x0627_0214);
        assert_eq!(steam_adler32(b""), 0);
        assert_eq!(steam_adler32(b"test chunk data!"), {
            // naive zero-seed reference
            let mut a: u32 = 0;
            let mut b: u32 = 0;
            for &byte in b"test chunk data!" {
                a = (a + byte as u32) % 65521;
                b = (b + a) % 65521;
            }
            (b << 16) | a
        });
    }

    fn encrypt_wire(key: &[u8; 32], frame: &[u8]) -> Vec<u8> {
        let iv = [9u8; 16];
        let enc_iv = cbc::Encryptor::<Aes256>::new_from_slices(key, &[0u8; 16])
            .unwrap()
            .encrypt_padded_vec::<aes::cipher::block_padding::NoPadding>(&iv);
        let enc_body = cbc::Encryptor::<Aes256>::new_from_slices(key, &iv)
            .unwrap()
            .encrypt_padded_vec::<Pkcs7>(frame);
        let mut wire = enc_iv;
        wire.extend_from_slice(&enc_body);
        wire
    }

    fn vzstd_frame(plaintext: &[u8]) -> Vec<u8> {
        let compressed = zstd::bulk::compress(plaintext, 3).unwrap();
        let mut frame = Vec::new();
        frame.extend_from_slice(b"VSZa");
        frame.extend_from_slice(&0u32.to_le_bytes());
        frame.extend_from_slice(&compressed);
        frame.extend_from_slice(&0u32.to_le_bytes());
        frame.extend_from_slice(&(plaintext.len() as u64).to_le_bytes());
        frame.extend_from_slice(b"zsv");
        frame
    }

    #[test]
    fn vzstd_roundtrip_and_checksum_verify() {
        let key = DepotKey([0x42; 32]);
        let plain: Vec<u8> = (0..50_000u32).map(|i| (i % 251) as u8).collect();
        let wire = encrypt_wire(&key.0, &vzstd_frame(&plain));
        let out = process_chunk(&wire, &key, plain.len() as u32, steam_adler32(&plain)).unwrap();
        assert_eq!(out, plain);

        // Wrong key must fail (checksum or crypto).
        let wrong = DepotKey([0x43; 32]);
        assert!(process_chunk(&wire, &wrong, plain.len() as u32, steam_adler32(&plain)).is_err());
        // Wrong expected checksum must fail.
        assert!(process_chunk(&wire, &key, plain.len() as u32, 0xDEADBEEF).is_err());
    }

    fn lzma_stream(plain: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        lzma_rs::lzma_compress(&mut std::io::Cursor::new(plain), &mut out).unwrap();
        out
    }

    #[test]
    fn vzlzma_roundtrip() {
        let key = DepotKey([0x42; 32]);
        let plain: Vec<u8> = (0..50_000u32).map(|i| (i % 251) as u8).collect();
        let stream = lzma_stream(&plain);
        // VZa frame: "VZa"(3) + CRC32(4) + props(5) + data(N) + CRC32(4) +
        // orig_size(4) + "zv"(2). Props/size come from the raw LZMA stream
        // header (props 5 + uncompressed_size 8) the way Steam writes it.
        let mut frame = Vec::new();
        frame.extend_from_slice(b"VZa");
        frame.extend_from_slice(&0u32.to_le_bytes());
        frame.extend_from_slice(&stream[..5]);
        frame.extend_from_slice(&stream[13..]);
        frame.extend_from_slice(&0u32.to_le_bytes());
        frame.extend_from_slice(&(plain.len() as u32).to_le_bytes());
        frame.extend_from_slice(b"zv");
        let wire = encrypt_wire(&key.0, &frame);
        let out = process_chunk(&wire, &key, plain.len() as u32, steam_adler32(&plain)).unwrap();
        assert_eq!(out, plain);
    }

    #[test]
    fn raw_lzma_roundtrip() {
        let key = DepotKey([0x42; 32]);
        let plain: Vec<u8> = (0..50_000u32).map(|i| (i % 251) as u8).collect();
        let stream = lzma_stream(&plain);
        // Default LZMA props byte is 0x5D — the sniffing prefix for raw LZMA.
        assert_eq!(stream[0], 0x5D);
        let wire = encrypt_wire(&key.0, &stream);
        let out = process_chunk(&wire, &key, plain.len() as u32, steam_adler32(&plain)).unwrap();
        assert_eq!(out, plain);
    }

    #[test]
    fn zip_roundtrip() {
        let key = DepotKey([0x42; 32]);
        let plain: Vec<u8> = (0..50_000u32).map(|i| (i % 251) as u8).collect();
        let mut cursor = std::io::Cursor::new(Vec::new());
        {
            let mut zw = zip::ZipWriter::new(&mut cursor);
            let opts = zip::write::SimpleFileOptions::default();
            zw.start_file("chunk", opts).unwrap();
            std::io::Write::write_all(&mut zw, &plain).unwrap();
            zw.finish().unwrap();
        }
        let wire = encrypt_wire(&key.0, &cursor.into_inner());
        let out = process_chunk(&wire, &key, plain.len() as u32, steam_adler32(&plain)).unwrap();
        assert_eq!(out, plain);
    }

    #[test]
    fn stored_roundtrip() {
        let key = DepotKey([0x42; 32]);
        // No compression magic prefix: stored chunks pass through raw.
        let plain: Vec<u8> = b"hello stored chunk payload, uncompressed!".repeat(64);
        let wire = encrypt_wire(&key.0, &plain);
        let out = process_chunk(&wire, &key, plain.len() as u32, steam_adler32(&plain)).unwrap();
        assert_eq!(out, plain);
    }

    #[test]
    fn oversized_expected_size_rejected() {
        let key = DepotKey([0x42; 32]);
        let wire = encrypt_wire(&key.0, b"tiny");
        let err = process_chunk(&wire, &key, MAX_CHUNK_UNCOMPRESSED_BYTES + 1, 0).unwrap_err();
        assert!(matches!(err, ChunkError::Oversized { .. }));
    }

    #[test]
    fn zip_decompress_rejects_oversized_payload_early() {
        let mut cursor = std::io::Cursor::new(Vec::new());
        {
            let mut zw = zip::ZipWriter::new(&mut cursor);
            let opts = zip::write::SimpleFileOptions::default();
            zw.start_file("chunk", opts).unwrap();
            std::io::Write::write_all(&mut zw, &[0xAB; 4096]).unwrap();
            zw.finish().unwrap();
        }
        let zip_bytes = cursor.into_inner();
        let err = decompress(&zip_bytes, 128).unwrap_err();
        assert!(matches!(
            err,
            ChunkError::SizeMismatch { expected: 128, .. }
        ));
    }
}
