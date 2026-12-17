import concurrent.futures
import hashlib
import io
import logging
import os
import re
import struct
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List, Union, Callable

logger = logging.getLogger(__name__)


def normalize_filelist_line(raw_line: str) -> Optional[str]:
    """Normalize one selective ``-filelist`` entry without corrupting ``regex:`` escapes.

    Literal paths normalize Windows backslashes to forward slashes. ``regex:``
    patterns are preserved verbatim (raises ``ValueError`` if empty after
    ``regex:``). Blank lines and ``#`` comments return ``None``.
    """
    line = (raw_line or "").strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("regex:"):
        pattern = line[len("regex:") :]
        if not pattern:
            raise ValueError("empty regex: pattern in selective filelist")
        return line
    return line.replace("\\", "/")


def sanitize_manifest_bytes(manifest_bytes: bytes) -> bytes:
    """
    Sanitize null characters from filenames and linktargets in a DepotManifest.
    Returns cleaned serialized manifest bytes (uncompressed).
    If no null characters are present or parsing fails, returns original bytes.
    """
    if not manifest_bytes:
        return manifest_bytes
    try:
        from steam.core.manifest import DepotManifest
        dm = DepotManifest(manifest_bytes)
        modified = False
        if hasattr(dm, "payload") and hasattr(dm.payload, "mappings"):
            for m in dm.payload.mappings:
                if hasattr(m, "filename") and m.filename:
                    if isinstance(m.filename, str) and "\x00" in m.filename:
                        m.filename = m.filename.replace("\x00", "")
                        modified = True
                    elif isinstance(m.filename, bytes) and b"\x00" in m.filename:
                        m.filename = m.filename.replace(b"\x00", b"").decode("utf-8", errors="replace")
                        modified = True
                if hasattr(m, "linktarget") and m.linktarget:
                    if isinstance(m.linktarget, str) and "\x00" in m.linktarget:
                        m.linktarget = m.linktarget.replace("\x00", "")
                        modified = True
                    elif isinstance(m.linktarget, bytes) and b"\x00" in m.linktarget:
                        m.linktarget = m.linktarget.replace(b"\x00", b"").decode("utf-8", errors="replace")
                        modified = True
        if modified:
            return dm.serialize(compress=False)
    except Exception as e:
        logger.debug(f"[ManifestResolver] Failed to sanitize manifest bytes: {e}")
    return manifest_bytes


def sanitize_manifest_file(file_path: Union[str, Path]) -> bool:
    """
    Sanitizes null characters in-place in a manifest file on disk if needed.
    Returns True if the file was modified, False otherwise.
    """
    p = Path(file_path)
    if not p.is_file():
        return False
    try:
        raw = p.read_bytes()
        cleaned = sanitize_manifest_bytes(raw)
        if cleaned != raw:
            p.write_bytes(cleaned)
            logger.info(f"[ManifestResolver] Sanitized null characters in manifest: {p.name}")
            return True
    except Exception as e:
        logger.debug(f"[ManifestResolver] Failed to sanitize manifest file {file_path}: {e}")
    return False


_PAYLOAD_MAGICS = (0x71F617D0, 0x1B81B817)
_METADATA_MAGICS = (0x1F4812BE, 0x1F4DB10B)
_SIGNATURE_MAGICS = (0x1B81B813, 0x1B81B817)
_EOF_MAGICS = (0x32C415AB, 0xD64BF064)
_MAX_MANIFEST_BYTES = 128 * 1024 * 1024
_FLAG_DIRECTORY = 0x40
_FLAG_SYMLINK = 0x200


@dataclass(frozen=True)
class ManifestValidationResult:
    """Structured result from Valve manifest structure and identity checks."""

    valid: bool
    structurally_valid: bool
    reason: str
    depot_id: Optional[int] = None
    manifest_id: Optional[int] = None
    has_metadata: bool = False
    identity_present: bool = False
    compressed: bool = False
    mismatch: bool = False
    legacy_missing_identity: bool = False


def _read_varint(buf: bytes, pos: int, end: int) -> Tuple[int, int]:
    """Decode an unsigned base-128 protobuf varint within ``[pos, end)``."""
    val = 0
    shift = 0
    while True:
        if pos >= end or shift > 63:
            raise ValueError("truncated or overflowing protobuf varint")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7


def _validate_chunk_data(section: bytes) -> Tuple[Optional[int], int]:
    """Validate protobuf framing and fields inside ``FileMapping.ChunkData``."""
    pos = 0
    end = len(section)
    offset: Optional[int] = None
    orig_size = 0
    while pos < end:
        tag, pos = _read_varint(section, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("invalid protobuf field number 0 in chunk")
        if wire_type == 0:
            val, pos = _read_varint(section, pos, end)
            if field_num in (1,):
                raise ValueError("invalid wire type for chunk sha")
            if field_num == 2 and val > 0xFFFFFFFF:
                raise ValueError("chunk crc varint exceeds uint32")
            elif field_num == 3:
                offset = int(val)
            elif field_num == 4:
                if val > 0xFFFFFFFF:
                    raise ValueError("chunk cb_original exceeds uint32")
                orig_size = int(val)
            elif field_num == 5 and val > 0xFFFFFFFF:
                raise ValueError("chunk cb_compressed exceeds uint32")
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("truncated protobuf fixed64 in chunk")
            pos += 8
        elif wire_type == 2:
            if field_num in (2, 3, 4, 5):
                raise ValueError("invalid wire type for scalar chunk field")
            length, pos = _read_varint(section, pos, end)
            if length > end - pos:
                raise ValueError("truncated protobuf length-delimited field in chunk")
            chunk_bytes = section[pos : pos + length]
            pos += length
            if field_num == 1 and length not in (0, 20):
                raise ValueError(f"invalid chunk SHA length {length}")
            _ = chunk_bytes
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("truncated protobuf fixed32 in chunk")
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type} in chunk")
    return offset, orig_size


def _validate_file_mapping(section: bytes) -> None:
    """Validate nested protobuf framing and chunk tiling of ``FileMapping``."""
    pos = 0
    end = len(section)
    size = 0
    flags = 0
    has_linktarget = False
    chunks: List[Tuple[Optional[int], int]] = []

    while pos < end:
        tag, pos = _read_varint(section, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("invalid protobuf field number 0 in file mapping")
        if wire_type == 0:
            val, pos = _read_varint(section, pos, end)
            if field_num in (1, 4, 5, 6, 7):
                raise ValueError(f"invalid wire type for file mapping field {field_num}")
            if field_num == 2:
                size = int(val)
            elif field_num == 3:
                if val > 0xFFFFFFFF:
                    raise ValueError("file mapping flags exceed uint32")
                flags = int(val)
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("truncated protobuf fixed64 in file mapping")
            pos += 8
        elif wire_type == 2:
            if field_num in (2, 3):
                raise ValueError(f"invalid wire type for scalar file mapping field {field_num}")
            length, pos = _read_varint(section, pos, end)
            if length > end - pos:
                raise ValueError("truncated protobuf length-delimited field in file mapping")
            field_bytes = section[pos : pos + length]
            pos += length
            if field_num == 1:
                try:
                    field_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise ValueError(f"invalid UTF-8 filename in file mapping: {e}") from e
            elif field_num in (4, 5):
                if length not in (0, 20):
                    raise ValueError(f"invalid SHA length {length} in file mapping field {field_num}")
            elif field_num == 6:
                chunks.append(_validate_chunk_data(field_bytes))
            elif field_num == 7:
                try:
                    field_bytes.decode("utf-8")
                except UnicodeDecodeError as e:
                    raise ValueError(f"invalid UTF-8 linktarget in file mapping: {e}") from e
                has_linktarget = bool(field_bytes)
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("truncated protobuf fixed32 in file mapping")
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type} in file mapping")

    is_dir = bool(flags & _FLAG_DIRECTORY)
    is_symlink = bool(flags & _FLAG_SYMLINK) or has_linktarget
    if not is_dir and not is_symlink and size > 0:
        if not chunks:
            raise ValueError("non-empty regular file has no chunks")
        if any(off is not None for off, _ in chunks):
            if any(off is None for off, _ in chunks):
                raise ValueError("mixed offset/offsetless chunks in file mapping")
            ordered = sorted((int(off), orig) for off, orig in chunks)  # type: ignore[arg-type]
            cursor = 0
            for off, orig in ordered:
                if off != cursor:
                    raise ValueError(f"chunk offset gap/overlap (expected {cursor}, got {off})")
                cursor += orig
            if cursor != size:
                raise ValueError(f"chunk sizes sum to {cursor}, expected {size}")


def _validate_payload_protobuf(section: bytes) -> None:
    """Validate ``ContentManifestPayload`` and every nested ``FileMapping``."""
    pos = 0
    end = len(section)
    while pos < end:
        tag, pos = _read_varint(section, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("invalid protobuf field number 0 in payload")
        if wire_type == 0:
            if field_num == 1:
                raise ValueError("invalid wire type for payload mappings")
            _, pos = _read_varint(section, pos, end)
        elif wire_type == 1:
            if field_num == 1:
                raise ValueError("invalid wire type for payload mappings")
            if pos + 8 > end:
                raise ValueError("truncated protobuf fixed64 in payload")
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(section, pos, end)
            if length > end - pos:
                raise ValueError("truncated protobuf length-delimited field in payload")
            mapping_bytes = section[pos : pos + length]
            pos += length
            if field_num == 1:
                _validate_file_mapping(mapping_bytes)
        elif wire_type == 5:
            if field_num == 1:
                raise ValueError("invalid wire type for payload mappings")
            if pos + 4 > end:
                raise ValueError("truncated protobuf fixed32 in payload")
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type} in payload")


def _validate_protobuf_wire(section: bytes, *, parse_metadata: bool = False) -> Tuple[Optional[int], Optional[int]]:
    """Validate protobuf wire framing across ``Metadata`` or ``Signature`` sections.

    When ``parse_metadata`` is True, extracts ``depot_id`` (field 1, uint32)
    and ``gid_manifest`` (field 2, uint64) from ``ContentManifestMetadata``.
    """
    pos = 0
    end = len(section)
    depot_id: Optional[int] = None
    manifest_id: Optional[int] = None

    while pos < end:
        tag, pos = _read_varint(section, pos, end)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0:
            raise ValueError("invalid protobuf field number 0")
        if wire_type == 0:
            val, pos = _read_varint(section, pos, end)
            if parse_metadata:
                if field_num == 1:
                    if val > 0xFFFFFFFF:
                        raise ValueError("metadata depot_id exceeds uint32")
                    depot_id = int(val)
                elif field_num == 2:
                    manifest_id = int(val & 0xFFFFFFFFFFFFFFFF)
                elif field_num in (3, 7, 8, 9) and val > 0xFFFFFFFF:
                    raise ValueError(f"metadata uint32 field {field_num} overflow")
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("truncated protobuf fixed64")
            pos += 8
        elif wire_type == 2:
            if parse_metadata and field_num in (1, 2, 3, 4, 5, 6, 7, 8, 9):
                raise ValueError("invalid wire type for scalar metadata field")
            length, pos = _read_varint(section, pos, end)
            if length > end - pos:
                raise ValueError("truncated protobuf length-delimited field")
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("truncated protobuf fixed32")
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")

    return depot_id, manifest_id


def _unwrap_single_zip_manifest(raw: bytes) -> Tuple[Optional[bytes], Optional[str]]:
    """Unwrap a CDN/serialized single-manifest ZIP (``'z'`` or ``*.manifest``)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            members = [m for m in zf.infolist() if not m.is_dir()]
            if len(members) != 1:
                return None, (
                    f"manifest ZIP archive must contain exactly 1 manifest entry (found {len(members)})"
                )
            entry = members[0]
            base = os.path.basename(entry.filename.replace("\\", "/")).lower()
            if base != "z" and not base.endswith(".manifest"):
                return None, f"unexpected ZIP member {entry.filename!r}; expected 'z' or *.manifest"
            if entry.file_size > _MAX_MANIFEST_BYTES:
                return None, f"ZIP manifest entry exceeds max size ({entry.file_size} bytes)"
            with zf.open(entry, "r") as member_stream:
                inner = member_stream.read(_MAX_MANIFEST_BYTES + 1)
            if len(inner) > _MAX_MANIFEST_BYTES:
                return None, f"uncompressed manifest exceeds max size ({len(inner)} bytes)"
            if inner[:4] == b"PK\x03\x04":
                return None, "nested ZIP inside manifest archive is invalid"
            return inner, None
    except zipfile.BadZipFile as e:
        return None, f"corrupt manifest ZIP container: {e}"
    except Exception as e:
        return None, f"failed reading ZIP manifest: {e}"


def _inspect_manifest_bytes(raw: bytes, *, allow_zip: bool = True) -> ManifestValidationResult:
    """Parse Valve V4/V5 binary sections in pure Python without filename trust."""
    if not isinstance(raw, (bytes, bytearray)):
        return ManifestValidationResult(False, False, "manifest data is not bytes")
    raw_bytes = bytes(raw)
    if not raw_bytes:
        return ManifestValidationResult(False, False, "manifest payload is empty")
    if len(raw_bytes) > _MAX_MANIFEST_BYTES:
        return ManifestValidationResult(
            False, False, f"manifest payload exceeds max size ({len(raw_bytes)} bytes)"
        )
    if len(raw_bytes) < 12:
        return ManifestValidationResult(
            False, False, f"manifest payload too small ({len(raw_bytes)} bytes)"
        )

    compressed = False
    stream = raw_bytes
    if raw_bytes[:4] == b"PK\x03\x04":
        if not allow_zip:
            return ManifestValidationResult(
                False, False, "payload is a ZIP container, not a raw DepotManifest"
            )
        inner, zip_err = _unwrap_single_zip_manifest(raw_bytes)
        if zip_err or inner is None:
            return ManifestValidationResult(False, False, zip_err or "invalid ZIP manifest")
        stream = inner
        compressed = True
        if len(stream) < 12:
            return ManifestValidationResult(
                False,
                False,
                f"uncompressed manifest payload too small ({len(stream)} bytes)",
                compressed=True,
            )

    pos = 0
    total_len = len(stream)
    payload_seen = False
    is_v5_payload = False
    has_metadata = False
    signature_seen = False
    eof_seen = False
    depot_id: Optional[int] = None
    manifest_id: Optional[int] = None

    while pos + 4 <= total_len:
        magic = struct.unpack_from("<I", stream, pos)[0]
        pos += 4

        if magic in _EOF_MAGICS:
            eof_seen = True
            break

        if not payload_seen and magic not in _PAYLOAD_MAGICS and magic not in _METADATA_MAGICS and magic not in _SIGNATURE_MAGICS:
            return ManifestValidationResult(
                False,
                False,
                f"payload lacks the Valve manifest magic (unrecognized header 0x{magic:08X})",
                compressed=compressed,
            )

        if pos + 4 > total_len:
            return ManifestValidationResult(
                False,
                False,
                f"truncated manifest section header after 0x{magic:08X}",
                compressed=compressed,
            )
        sec_len = struct.unpack_from("<I", stream, pos)[0]
        pos += 4
        if sec_len > total_len - pos:
            return ManifestValidationResult(
                False,
                False,
                f"truncated manifest section 0x{magic:08X} (need {sec_len} bytes, have {total_len - pos})",
                compressed=compressed,
            )
        section = stream[pos : pos + sec_len]
        pos += sec_len

        if magic == 0x71F617D0 or (magic == 0x1B81B817 and not payload_seen):
            if payload_seen:
                return ManifestValidationResult(
                    False,
                    False,
                    "duplicate manifest payload section",
                    compressed=compressed,
                )
            try:
                _validate_payload_protobuf(section)
            except ValueError as e:
                return ManifestValidationResult(
                    False,
                    False,
                    f"malformed manifest payload protobuf: {e}",
                    compressed=compressed,
                )
            payload_seen = True
            is_v5_payload = magic == 0x1B81B817
        elif magic in _METADATA_MAGICS:
            try:
                sec_depot, sec_gid = _validate_protobuf_wire(section, parse_metadata=True)
            except ValueError as e:
                return ManifestValidationResult(
                    False,
                    False,
                    f"malformed manifest metadata protobuf: {e}",
                    compressed=compressed,
                )
            if has_metadata:
                if sec_depot != depot_id or sec_gid != manifest_id:
                    return ManifestValidationResult(
                        False,
                        False,
                        "conflicting duplicate manifest metadata sections",
                        compressed=compressed,
                    )
            else:
                has_metadata = True
                depot_id = sec_depot
                manifest_id = sec_gid
        elif magic in _SIGNATURE_MAGICS:
            try:
                _validate_protobuf_wire(section, parse_metadata=False)
            except ValueError as e:
                return ManifestValidationResult(
                    False,
                    False,
                    f"malformed manifest signature protobuf: {e}",
                    compressed=compressed,
                )
            signature_seen = True
        else:
            # Unknown forward-compatible section after payload; length already bounds-checked.
            continue

    if not payload_seen:
        return ManifestValidationResult(
            False,
            False,
            "manifest is missing payload section",
            compressed=compressed,
        )

    if not eof_seen:
        if pos < total_len:
            return ManifestValidationResult(
                False,
                False,
                f"truncated trailer or end-of-manifest marker ({total_len - pos} trailing bytes)",
                compressed=compressed,
            )
        if has_metadata or signature_seen or is_v5_payload:
            return ManifestValidationResult(
                False,
                False,
                "missing end-of-manifest marker",
                compressed=compressed,
            )
    elif pos < total_len:
        return ManifestValidationResult(
            False,
            False,
            f"unexpected trailing bytes after end-of-manifest marker ({total_len - pos} bytes)",
            compressed=compressed,
        )

    identity_present = depot_id is not None or manifest_id is not None
    legacy_missing = not has_metadata or depot_id is None or manifest_id is None
    return ManifestValidationResult(
        valid=True,
        structurally_valid=True,
        reason="ok" if not legacy_missing else "ok (legacy manifest without metadata identity)",
        depot_id=depot_id,
        manifest_id=manifest_id,
        has_metadata=has_metadata,
        identity_present=identity_present,
        compressed=compressed,
        mismatch=False,
        legacy_missing_identity=legacy_missing,
    )


def _read_manifest_source(data: Union[bytes, bytearray, str, Path]) -> Tuple[Optional[bytes], Optional[str]]:
    if isinstance(data, (str, Path)):
        p = Path(data)
        try:
            if not p.is_file():
                return None, "manifest file missing on disk"
            st = p.stat()
            if st.st_size == 0:
                return None, "manifest file is empty (0 bytes)"
            if st.st_size > _MAX_MANIFEST_BYTES:
                return None, f"manifest file exceeds max size ({st.st_size} bytes)"
            return p.read_bytes(), None
        except OSError as e:
            return None, f"manifest read error: {e}"
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(raw_val := data)
        if not raw:
            return None, "manifest payload is empty"
        if len(raw) > _MAX_MANIFEST_BYTES:
            return None, f"manifest payload exceeds max size ({len(raw)} bytes)"
        _ = raw_val
        return raw, None
    return None, "unsupported manifest input type"


def manifest_identity_of(
    data: Union[bytes, bytearray, str, Path], *, allow_zip: bool = True
) -> Tuple[Optional[int], Optional[int]]:
    """Return ``(depot_id, manifest_id)`` parsed strictly from manifest bytes."""
    raw, err = _read_manifest_source(data)
    if err or raw is None:
        return None, None
    res = _inspect_manifest_bytes(raw, allow_zip=allow_zip)
    if not res.structurally_valid:
        return None, None
    return res.depot_id, res.manifest_id


def validate_manifest_identity(
    data: Union[bytes, bytearray, str, Path],
    expected_depot_id: Optional[Union[str, int]] = None,
    expected_manifest_id: Optional[Union[str, int]] = None,
    *,
    allow_zip: bool = True,
    require_identity: bool = False,
) -> ManifestValidationResult:
    """Validate structural integrity and internal ``depot_id``/``gid_manifest`` identity."""
    raw, read_err = _read_manifest_source(data)
    if read_err or raw is None:
        return ManifestValidationResult(False, False, read_err or "unreadable manifest")

    parsed = _inspect_manifest_bytes(raw, allow_zip=allow_zip)
    if not parsed.structurally_valid:
        return parsed

    exp_depot: Optional[int] = None
    if expected_depot_id is not None and str(expected_depot_id).strip() != "":
        try:
            exp_depot = int(str(expected_depot_id).strip())
        except ValueError:
            return ManifestValidationResult(
                False,
                parsed.structurally_valid,
                f"invalid expected depot ID {expected_depot_id!r}",
                depot_id=parsed.depot_id,
                manifest_id=parsed.manifest_id,
                has_metadata=parsed.has_metadata,
                identity_present=parsed.identity_present,
                compressed=parsed.compressed,
            )

    exp_gid: Optional[int] = None
    if expected_manifest_id is not None and str(expected_manifest_id).strip() not in ("", "0"):
        try:
            exp_gid = int(str(expected_manifest_id).strip())
        except ValueError:
            return ManifestValidationResult(
                False,
                parsed.structurally_valid,
                f"invalid expected manifest GID {expected_manifest_id!r}",
                depot_id=parsed.depot_id,
                manifest_id=parsed.manifest_id,
                has_metadata=parsed.has_metadata,
                identity_present=parsed.identity_present,
                compressed=parsed.compressed,
            )
        if exp_gid <= 0 or exp_gid > 0xFFFFFFFFFFFFFFFF:
            return ManifestValidationResult(
                False,
                parsed.structurally_valid,
                f"expected manifest GID out of uint64 range: {exp_gid}",
                depot_id=parsed.depot_id,
                manifest_id=parsed.manifest_id,
                has_metadata=parsed.has_metadata,
                identity_present=parsed.identity_present,
                compressed=parsed.compressed,
            )

    if exp_depot is not None and parsed.depot_id is not None and parsed.depot_id != exp_depot:
        return ManifestValidationResult(
            valid=False,
            structurally_valid=True,
            reason=f"depot mismatch: requested depot {exp_depot}, manifest contains depot {parsed.depot_id}",
            depot_id=parsed.depot_id,
            manifest_id=parsed.manifest_id,
            has_metadata=parsed.has_metadata,
            identity_present=parsed.identity_present,
            compressed=parsed.compressed,
            mismatch=True,
            legacy_missing_identity=False,
        )

    if exp_gid is not None and parsed.manifest_id is not None and parsed.manifest_id != exp_gid:
        return ManifestValidationResult(
            valid=False,
            structurally_valid=True,
            reason=(
                f"manifest GID mismatch for depot {exp_depot or parsed.depot_id or '?'}: "
                f"requested {exp_gid}, manifest contains {parsed.manifest_id}"
            ),
            depot_id=parsed.depot_id,
            manifest_id=parsed.manifest_id,
            has_metadata=parsed.has_metadata,
            identity_present=parsed.identity_present,
            compressed=parsed.compressed,
            mismatch=True,
            legacy_missing_identity=False,
        )

    missing_required = (
        (exp_depot is not None and parsed.depot_id is None)
        or (exp_gid is not None and parsed.manifest_id is None)
    )
    if require_identity and missing_required:
        return ManifestValidationResult(
            valid=False,
            structurally_valid=True,
            reason="manifest is missing required internal depot/GID metadata",
            depot_id=parsed.depot_id,
            manifest_id=parsed.manifest_id,
            has_metadata=parsed.has_metadata,
            identity_present=parsed.identity_present,
            compressed=parsed.compressed,
            mismatch=False,
            legacy_missing_identity=True,
        )

    return parsed


def validate_manifest_reason(data: Union[bytes, str, Path]) -> Tuple[bool, str]:
    """Validate whether data or a file on disk is a parseable Steam DepotManifest.

    Returns ``(True, "ok")`` when valid, or ``(False, reason)`` describing why
    validation failed so callers can report concrete diagnostics.
    """
    try:
        if isinstance(data, (str, Path)):
            p = Path(data)
            if not p.is_file():
                return False, "manifest file missing on disk"
            sz = p.stat().st_size
            if sz == 0:
                return False, "manifest file is empty (0 bytes)"
            raw = p.read_bytes()
        else:
            raw = data
        if not raw:
            return False, "manifest payload is empty"
        if len(raw) < 16:
            return False, f"manifest payload too small ({len(raw)} bytes)"
    except Exception as e:
        return False, f"manifest read error: {e}"

    if raw[:4] == b"PK\x03\x04":
        return False, "payload is a ZIP container, not a DepotManifest"

    try:
        from steam.core.manifest import DepotManifest
    except ImportError:
        # Never treat a missing optional validator package as a corrupt manifest.
        # Fall back to the Valve manifest magic only: a ZIP container (the Hubcap
        # bundle) is not a DepotManifest and must not be accepted as one here.
        if raw[:4] == b"\xd0\x17\xf6\x71":
            return True, "ok (magic verified; steam.core.manifest unavailable)"
        parsed_fallback = _inspect_manifest_bytes(raw, allow_zip=False)
        if parsed_fallback.structurally_valid:
            return True, parsed_fallback.reason
        return False, "validator unavailable and payload lacks Valve manifest magic"

    if raw[:4] == b"\xd0\x17\xf6\x71":
        try:
            dm = DepotManifest(raw)
            if not (hasattr(dm, "payload") and hasattr(dm.payload, "mappings")):
                return False, "parsed manifest has no payload mappings"
            parsed_v4 = _inspect_manifest_bytes(raw, allow_zip=False)
            if not parsed_v4.structurally_valid:
                return False, parsed_v4.reason
            return True, "ok"
        except Exception as e:
            parsed_v4 = _inspect_manifest_bytes(raw, allow_zip=False)
            if parsed_v4.structurally_valid and not parsed_v4.has_metadata:
                return True, parsed_v4.reason
            return False, f"manifest parse error: {e}"

    parsed = _inspect_manifest_bytes(raw, allow_zip=False)
    if parsed.structurally_valid:
        return True, parsed.reason
    return False, parsed.reason


def is_valid_manifest(data: Union[bytes, str, Path]) -> bool:
    """
    Validates whether data or a file on disk represents a valid, parseable Steam DepotManifest.
    """
    ok, _ = validate_manifest_reason(data)
    return ok


def atomic_write_bytes(dest_path: Union[str, Path], payload: bytes) -> None:
    """Write ``payload`` atomically to ``dest_path`` with fsync and temp cleanup."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.tmp-",
        dir=str(dest.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = f.write(view[written:])
                if n is None:
                    raise OSError("short write")
                written += n
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest)
        try:
            dir_fd = os.open(str(dest.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as dir_err:
            logger.debug(f"[ManifestResolver] Parent dir fsync skipped for {dest}: {dir_err}")
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as rm_err:
            logger.debug(f"[ManifestResolver] Temp manifest cleanup skipped for {tmp_path}: {rm_err}")
        raise


def cached_target_manifest(depot_id, manifest_id):
    """Reuse a validated acquisition, never as evidence of the installed build."""
    from utils.helpers import get_base_path

    if not all(str(n).isdecimal() and 0 < int(n) < 2**64 for n in (depot_id, manifest_id)):
        return None
    path = Path(get_base_path()) / "manifests" / f"{depot_id}_{manifest_id}.manifest"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 512 * 1024 * 1024:
            return None
        raw = path.read_bytes()
    except OSError as exc:
        logger.debug("Cannot read cached manifest for depot %s: %s", depot_id, exc)
        return None
    if validate_manifest_identity(raw, depot_id, manifest_id, allow_zip=False, require_identity=True).valid:
        return raw
    return None


def write_validated_manifest_bytes(
    dest_path: Union[str, Path],
    raw_bytes: Union[bytes, bytearray],
    expected_depot_id: Optional[Union[str, int]] = None,
    expected_manifest_id: Optional[Union[str, int]] = None,
    *,
    allow_zip: bool = True,
    require_identity: bool = False,
    sanitize: bool = False,
    write_sha: bool = False,
) -> Tuple[bool, str, Optional[bytes]]:
    """Validate manifest bytes first and publish atomically (never clobbering on error)."""
    if not isinstance(raw_bytes, (bytes, bytearray)):
        return False, "manifest payload is not bytes", None
    data = bytes(raw_bytes)
    if sanitize:
        data = sanitize_manifest_bytes(data)

    res = validate_manifest_identity(
        data,
        expected_depot_id=expected_depot_id,
        expected_manifest_id=expected_manifest_id,
        allow_zip=allow_zip,
        require_identity=require_identity,
    )
    if not res.valid:
        return False, res.reason, None

    atomic_write_bytes(dest_path, data)
    if write_sha:
        digest = hashlib.sha1(data).digest()
        atomic_write_bytes(f"{dest_path}.sha", digest)
    return True, res.reason, data


def copy_validated_manifest(
    src_path: Union[str, Path],
    dest_path: Union[str, Path],
    expected_depot_id: Optional[Union[str, int]] = None,
    expected_manifest_id: Optional[Union[str, int]] = None,
    *,
    allow_zip: bool = True,
    require_identity: bool = False,
    sanitize: bool = False,
    write_sha: bool = False,
) -> Tuple[bool, str, Optional[bytes]]:
    """Read source manifest once into memory, validate, and publish atomically."""
    raw, read_err = _read_manifest_source(src_path)
    if read_err or raw is None:
        return False, read_err or "unreadable source manifest", None
    return write_validated_manifest_bytes(
        dest_path,
        raw,
        expected_depot_id=expected_depot_id,
        expected_manifest_id=expected_manifest_id,
        allow_zip=allow_zip,
        require_identity=require_identity,
        sanitize=sanitize,
        write_sha=write_sha,
    )


def manifest_gid_of(data: Union[bytes, str, Path]) -> Optional[int]:
    """Return the internal manifest GID of a DepotManifest, or None.

    Uses the pure-Python V4/V5 binary section/protobuf parser across raw and
    compressed single-manifest inputs. Never raises; returns None if missing,
    malformed, or legacy payload-only without metadata.
    """
    _, manifest_id = manifest_identity_of(data, allow_zip=True)
    return manifest_id


def restore_depot_symlinks(manifest_source: Union[str, Path, bytes], install_dir: Union[str, Path]) -> List[Tuple[str, str]]:
    """
    Scans a Steam DepotManifest for symlink entries (flag 512 or linktarget specified)
    and ensures proper symbolic links are created on disk within install_dir.
    
    If a 0-byte placeholder or regular dummy file exists where the symlink should be,
    it is removed and replaced with the correct symbolic link.
    
    Returns a list of created/restored (link_path, target) tuples.
    """
    restored = []
    try:
        from steam.core.manifest import DepotManifest
        if isinstance(manifest_source, (str, Path)):
            p = Path(manifest_source)
            if not p.is_file() or p.stat().st_size == 0:
                return []
            raw = p.read_bytes()
        else:
            raw = manifest_source
            
        if not raw or len(raw) < 16:
            return []
            
        dm = DepotManifest(raw)
        if not hasattr(dm, "payload") or not hasattr(dm.payload, "mappings"):
            return []
            
        install_path = Path(install_dir)
        if not install_path.exists():
            return []

        # Containment root. Every destination is resolved and checked against
        # this before any filesystem mutation: `m.filename` is remote-supplied
        # and a value like "../../../home/user" (or an absolute path) would
        # otherwise escape the install directory and let us unlink/rmtree
        # arbitrary paths.
        try:
            install_root = install_path.resolve()
        except OSError as e:
            logger.warning(f"[ManifestResolver] Cannot resolve install dir {install_dir}: {e}")
            return []

        for m in dm.payload.mappings:
            is_symlink = bool(getattr(m, "flags", 0) & 512) or bool(getattr(m, "linktarget", None))
            if not is_symlink or not getattr(m, "linktarget", None):
                continue

            rel_path_str = str(m.filename or "").replace("\\", os.sep)
            if not rel_path_str.strip():
                continue
            # Reject absolute paths outright; ``Path("/a") / "/b"`` is "/b".
            if os.path.isabs(rel_path_str) or rel_path_str.startswith(("/", "\\")):
                logger.warning(
                    f"[ManifestResolver] Refusing absolute symlink path from manifest: {rel_path_str!r}"
                )
                continue

            dest_file = install_path / rel_path_str
            try:
                resolved_dest = dest_file.resolve()
            except OSError:
                resolved_dest = dest_file
            if resolved_dest != install_root and install_root not in resolved_dest.parents:
                logger.warning(
                    f"[ManifestResolver] Refusing symlink outside install dir: "
                    f"{rel_path_str!r} -> {resolved_dest}"
                )
                continue

            target_str = str(m.linktarget).replace("\\", "/")  # Unix relative target
            # The link target itself must also stay inside the install dir.
            try:
                resolved_target = (dest_file.parent / target_str).resolve()
            except OSError:
                resolved_target = None
            if resolved_target is not None and install_root not in resolved_target.parents:
                logger.warning(
                    f"[ManifestResolver] Refusing symlink target outside install dir: "
                    f"{rel_path_str!r} -> {target_str!r}"
                )
                continue

            try:
                dest_file.parent.mkdir(parents=True, exist_ok=True)

                # Check if it already exists as a symlink
                if dest_file.is_symlink():
                    try:
                        current_target = os.readlink(dest_file)
                        if current_target == target_str:
                            continue  # already correct
                    except OSError:
                        pass
                    dest_file.unlink(missing_ok=True)
                elif dest_file.exists():
                    # If it's a 0-byte placeholder regular file or broken entry, remove it
                    if dest_file.is_file() and dest_file.stat().st_size == 0:
                        dest_file.unlink()
                    elif dest_file.is_dir():
                        import shutil
                        shutil.rmtree(dest_file, ignore_errors=True)
                    else:
                        dest_file.unlink(missing_ok=True)

                os.symlink(target_str, dest_file)
                restored.append((str(dest_file), target_str))
                logger.info(f"[ManifestResolver] Restored symlink: {dest_file} -> {target_str}")
            except Exception as e:
                logger.warning(f"[ManifestResolver] Failed creating symlink {dest_file} -> {target_str}: {e}")
                
    except Exception as e:
        logger.debug(f"[ManifestResolver] Error parsing manifest for symlinks: {e}")
        
    return restored


def restore_all_game_symlinks(install_dir: Union[str, Path]) -> List[Tuple[str, str]]:
    """
    Checks .DepotDownloader/ in the game directory for all manifest files (*.manifest)
    and restores symlinks for each.
    """
    install_path = Path(install_dir)
    dd_dir = install_path / ".DepotDownloader"
    if not dd_dir.is_dir():
        return []
    total_restored = []
    for mf in dd_dir.glob("*.manifest"):
        res = restore_depot_symlinks(mf, install_path)
        total_restored.extend(res)
    return total_restored


def resolve_appid_from_depot(depot_id: str | int, *, proxy_url: Optional[str] = None, require_proxy: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Resolves the parent game AppID and game title from a Steam Depot ID.
    
    Checks in order:
    1. Local database (apps and steam_headers).
    2. DepotKeyManager (if cached).
    3. Steam Store API heuristics (e.g. depot_id // 10 * 10, depot_id - 1, etc.).
    4. Steam PICS fallback.
    """
    if not depot_id:
        return None, None

    depot_str = str(depot_id).strip()
    if not depot_str.isdigit():
        return None, None

    depot_int = int(depot_str)

    # 1. Local DepotKeyManager Query (Ground truth mapping of depot_id -> parent appid)
    try:
        from managers.depot_key_manager import DepotKeyManager, _lock
        dkm = DepotKeyManager()
        with _lock:
            conn = dkm._connect()
            cur = conn.cursor()
            cur.execute("SELECT appid FROM depot_keys WHERE depot_id = ?", (depot_str,))
            row = cur.fetchone()
            conn.close()
            if row and row[0]:
                aid = str(row[0])
                # Resolve title from local DB
                try:
                    from managers.db_manager import DatabaseManager
                    meta = DatabaseManager().get_app_info(aid)
                    if meta and meta.get("name"):
                        return aid, meta["name"]
                except Exception:
                    pass
                return aid, f"App {aid}"
    except Exception as e:
        logger.debug(f"[ManifestResolver] DepotKeyManager query for depot {depot_str} failed: {e}")

    # 2. Local Database Query
    try:
        from managers.db_manager import DatabaseManager
        db = DatabaseManager()
        with db._conn_lock:
            cur = db.conn.cursor()
            # Direct match
            cur.execute("SELECT appid, name FROM apps WHERE appid = ?", (depot_str,))
            row = cur.fetchone()
            if row and row["appid"]:
                return str(row["appid"]), str(row["name"] or f"App {row['appid']}")
    except Exception as e:
        logger.debug(f"[ManifestResolver] DB query for depot {depot_str} failed: {e}")

    # 3. Steam Store API Heuristic
    # Most Steam games allocate main depots as <appid> + 1, <appid> + 2, etc.
    # e.g. AppID 3159330 -> Depot 3159331; AppID 227900 -> Depot 227901.
    candidates: List[int] = []
    base_10 = (depot_int // 10) * 10
    if base_10 > 0:
        candidates.append(base_10)

    for offset in [0, -1, -2, -3, -4, -5, -10, 1, 2]:
        cand = depot_int + offset
        if cand > 0 and cand not in candidates:
            candidates.append(cand)

    # Network tiers below must honour a required route: normalize FIRST
    # (socks5 -> socks5h for remote DNS, malformed routes refuse here).
    # An invalid/unusable route falls back to the local tiers above with
    # ZERO network requests — never a direct Store/PICS call.
    from utils.kuroko.redact import normalize_proxy_route

    try:
        proxy_url = normalize_proxy_route(
            proxy_url, require_proxy=require_proxy, what="depot resolution"
        )
    except Exception:
        logger.debug(
            "[ManifestResolver] Depot resolution route is unusable; "
            "skipping Store/PICS network tiers"
        )
        return None, None
    if require_proxy and not str(proxy_url or "").strip():
        logger.debug(
            "[ManifestResolver] Depot resolution requires a proxy route but "
            "none was supplied; skipping Store/PICS network tiers"
        )
        return None, None
    _proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    _proxy_kw = {"proxies": _proxies} if proxy_url else {}

    import requests
    for cand in candidates:
        try:
            url = f"https://store.steampowered.com/api/appdetails?appids={cand}"
            resp = requests.get(url, timeout=3.5, **_proxy_kw).json()
            cand_str = str(cand)
            if resp.get(cand_str, {}).get("success"):
                data = resp[cand_str].get("data", {})
                app_type = data.get("type", "")
                name = data.get("name")
                if app_type in ("game", "dlc", "application", "demo") and name:
                    logger.info(f"[ManifestResolver] Resolved Depot {depot_str} -> AppID {cand} ({name}) via Store API")
                    return cand_str, name
        except Exception:
            continue

    # 4. Steam PICS Query
    try:
        from core.steam_api import get_depot_info_from_api
        _route_kw = (
            {"proxy_url": proxy_url, "require_proxy": require_proxy}
            if (proxy_url or require_proxy)
            else {}
        )
        for cand in candidates[:3]:
            info = get_depot_info_from_api(str(cand), **_route_kw)
            if info and info.get("name"):
                depots = info.get("depots") or {}
                if depot_str in depots or cand == depot_int:
                    logger.info(f"[ManifestResolver] Resolved Depot {depot_str} -> AppID {cand} ({info['name']}) via PICS")
                    return str(cand), info["name"]
    except Exception as e:
        from utils.kuroko.redact import redact_proxy_text

        logger.debug(
            f"[ManifestResolver] PICS query for depot {depot_str} failed: "
            f"{redact_proxy_text(e, proxy_url=proxy_url)}"
        )

    return None, None


def inspect_manifest_file(manifest_path: str | Path) -> Dict[str, Any]:
    """Inspects a Steam .manifest file directly without network requests.
    
    Returns depot_id, manifest_id (gid), total_size, file_count, executables, and creation_time.
    """
    path = Path(manifest_path)
    result: Dict[str, Any] = {
        "depot_id": "",
        "manifest_id": "",
        "total_size": 0,
        "file_count": 0,
        "executables": [],
        "creation_time": 0,
    }

    if not path.exists():
        return result

    # Extract depot_id and manifest_id from filename pattern: <depot_id>_<manifest_id>.manifest
    stem = path.stem
    parts = stem.split("_")
    if len(parts) >= 2 and parts[0].isdigit():
        result["depot_id"] = parts[0]
        result["manifest_id"] = parts[1]

    try:
        data = path.read_bytes()
        internal_depot, internal_gid = manifest_identity_of(data, allow_zip=True)
        if internal_depot is not None:
            result["depot_id"] = str(internal_depot)
        if internal_gid is not None:
            result["manifest_id"] = str(internal_gid)
        from steam.core.manifest import DepotManifest
        m = DepotManifest(data)
        if m.depot_id:
            result["depot_id"] = str(m.depot_id)
        if m.gid:
            result["manifest_id"] = str(m.gid)
        result["creation_time"] = int(m.creation_time or 0)

        total_bytes = 0
        executables = []
        file_count = 0

        if hasattr(m, "payload") and hasattr(m.payload, "mappings"):
            for mapping in m.payload.mappings:
                file_count += 1
                size = getattr(mapping, "size", 0)
                total_bytes += size
                fn = getattr(mapping, "filename", "")
                if fn.lower().endswith(".exe") and not fn.lower().endswith("crashreport.exe"):
                    executables.append(fn)

        result["total_size"] = total_bytes
        result["file_count"] = file_count
        result["executables"] = executables[:5]
    except Exception as e:
        logger.debug(f"[ManifestResolver] Failed to parse manifest binary for {path.name}: {e}")

    return result


def ensure_depot_keys_for_app(appid: str, depot_id: Optional[str] = None, *, proxy_url: Optional[str] = None, require_proxy: bool = False) -> Tuple[Dict[str, str], Optional[str], Dict[str, str]]:
    """Ensures depot keys and app token are stored locally for the given AppID.
    
    If missing, downloads the current bundle from Hubcap to acquire the depot keys,
    persists them into depot_keys.db, and returns (keys_dict, app_token, latest_manifests_dict).
    """
    keys: Dict[str, str] = {}
    token: Optional[str] = None
    latest_manifests: Dict[str, str] = {}

    if not appid or appid in ("0", "unknown"):
        return keys, token, latest_manifests

    # 1. Check local DepotKeyManager first for keys & token
    try:
        from managers.depot_key_manager import DepotKeyManager
        dkm = DepotKeyManager()
        cached_keys = dkm.get_depot_keys(appid) or {}
        cached_token = dkm.get_app_token(appid)
        if cached_keys and (depot_id is None or str(depot_id) in cached_keys):
            logger.info(f"[ManifestResolver] Found cached depot keys for AppID {appid} in depot_keys.db")
            keys = dict(cached_keys)
            token = cached_token
    except Exception as e:
        logger.debug(f"[ManifestResolver] Cache query failed: {e}")

    # 2. Check cached_luas directory for latest manifests (and keys/token if needed)
    try:
        from utils.helpers import get_base_path
        from core.tasks.process_zip_task import ProcessZipTask
        cached_lua_path = Path(get_base_path()) / "cached_luas" / f"{appid}.lua"
        if cached_lua_path.exists():
            content = cached_lua_path.read_text(encoding="utf-8", errors="ignore")
            tmp_game_data: Dict[str, Any] = {}
            ProcessZipTask._parse_lua(content, tmp_game_data)
            depots_map = tmp_game_data.get("depots", {})
            for d_id, d_info in depots_map.items():
                if isinstance(d_info, dict) and d_info.get("key"):
                    keys.setdefault(str(d_id), d_info["key"])
            if not token:
                token = ProcessZipTask._extract_app_token(content, appid)
            for d_id, m_id in tmp_game_data.get("manifests", {}).items():
                latest_manifests[str(d_id)] = str(m_id)
            if keys and (depot_id is None or str(depot_id) in keys) and latest_manifests:
                logger.info(f"[ManifestResolver] Recovered depot keys and latest manifests for AppID {appid} from cached_luas")
                return keys, token, latest_manifests
    except Exception as e:
        logger.debug(f"[ManifestResolver] Cached LUA parse failed: {e}")

    # If depot keys are already known locally, DO NOT spend an API token downloading the bundle
    if keys and (depot_id is None or str(depot_id) in keys):
        logger.info(f"[ManifestResolver] Depot keys for AppID {appid} already satisfied locally ({len(keys)} keys). Skipping Hubcap API download.")
        return keys, token, latest_manifests

    # 3. Only if keys are missing locally, fetch current bundle from Hubcap via morrenus_api.
    # A required route with no URL fails closed to the local tiers above:
    # never fall back to an unrouted bundle download.
    if require_proxy and not str(proxy_url or "").strip():
        logger.warning(
            "[ManifestResolver] Depot-key bundle fetch requires a proxy route "
            "but none was supplied; skipping network fetch"
        )
        return keys, token, latest_manifests
    # Normalize before the network tier (socks5 -> socks5h); a malformed
    # route falls back to the local tiers above with no bundle request.
    from utils.kuroko.redact import normalize_proxy_route

    try:
        proxy_url = normalize_proxy_route(
            proxy_url, require_proxy=require_proxy, what="depot key bundle fetch"
        )
    except Exception:
        logger.warning(
            "[ManifestResolver] Depot-key bundle route is unusable; "
            "skipping network fetch"
        )
        return keys, token, latest_manifests
    if not keys or (depot_id and str(depot_id) not in keys):
        try:
            from core import morrenus_api
            from core.tasks.process_zip_task import ProcessZipTask
            # Depot keys are branch-independent, but the "latest manifests" returned to
            # callers (e.g. the "Latest Live Build" import option) must be the ones for
            # the branch the user has selected for this game, not public.
            branch = morrenus_api.get_selected_branch(appid)
            logger.info(f"[ManifestResolver] Requesting manifest bundle from Hubcap for AppID {appid} (branch={branch}) to acquire depot keys & live manifests...")
            _route_kw = (
                {"proxy_url": proxy_url, "require_proxy": require_proxy}
                if (proxy_url or require_proxy)
                else {}
            )
            zip_path, err = morrenus_api.download_manifest(
                appid, branch=branch, **_route_kw
            )
            if zip_path and os.path.exists(zip_path):
                with zipfile.ZipFile(zip_path, "r") as zf:
                    lua_files = [f for f in zf.namelist() if f.endswith(".lua")]
                    if lua_files:
                        from utils.steam_manifest import tolerant_read_zip_member
                        lua_content = tolerant_read_zip_member(zf, lua_files[0], zip_path=zip_path).decode("utf-8", errors="ignore")
                        tmp_game_data = {}
                        ProcessZipTask._parse_lua(lua_content, tmp_game_data)
                        if not token:
                            token = ProcessZipTask._extract_app_token(lua_content, appid)
                        depots_map = tmp_game_data.get("depots", {})
                        for d_id, d_info in depots_map.items():
                            if isinstance(d_info, dict) and d_info.get("key"):
                                keys[str(d_id)] = d_info["key"]
                        for d_id, m_id in tmp_game_data.get("manifests", {}).items():
                            latest_manifests[str(d_id)] = str(m_id)

                        # Persist keys to depot_keys.db
                        if keys:
                            try:
                                from managers.depot_key_manager import DepotKeyManager
                                dkm = DepotKeyManager()
                                dkm.save_depot_keys(appid, keys)
                                if token:
                                    dkm.save_app_token(appid, token)
                                logger.info(f"[ManifestResolver] Saved {len(keys)} depot key(s) to depot_keys.db for AppID {appid}")
                            except Exception as _save_err:
                                logger.warning(f"[ManifestResolver] Failed to save keys to db: {_save_err}")

                        # Archive LUA
                        try:
                            from utils.helpers import get_base_path
                            lua_dir = Path(get_base_path()) / "cached_luas"
                            lua_dir.mkdir(parents=True, exist_ok=True)
                            (lua_dir / f"{appid}.lua").write_text(lua_content, encoding="utf-8")
                        except Exception:
                            pass

                    # Also grab all latest manifest IDs inside the bundle
                    for name in zf.namelist():
                        if name.endswith(".manifest"):
                            base = os.path.basename(name).replace(".manifest", "")
                            parts = base.split("_")
                            if len(parts) == 2:
                                latest_manifests[parts[0]] = parts[1]

                logger.info(f"[ManifestResolver] Successfully acquired {len(keys)} depot keys and {len(latest_manifests)} latest manifests for AppID {appid}")
            else:
                logger.warning(f"[ManifestResolver] Hubcap download_manifest failed for AppID {appid}: {err}")
        except Exception as e:
            from utils.kuroko.redact import redact_proxy_text

            logger.error(
                "[ManifestResolver] Failed to fetch companion bundle from Hubcap: "
                f"{redact_proxy_text(e, proxy_url=proxy_url)}"
            )

    return keys, token, latest_manifests


_RACE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="LiveMetaRace")


def race_live_metadata(
    appid: str,
    access_token: Optional[str] = None,
    timeout: float = 3.0,
    on_pics_verified: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Races Steam PICS, SteamCMD REST API, Hubcap, and local SteamDB cache in parallel.
    First responder to provide live buildid / title / manifests wins for fast subsecond UI,
    while Steam PICS is never killed and continues in the background to verify and reconcile
    ground truth against potentially stale SteamCMD data.
    """
    results: Dict[str, Any] = {
        "live_buildid": "",
        "game_name": "",
        "live_manifests": {},
        "winner": None,
        "verified_by_pics": False,
    }
    if not appid or str(appid) in ("0", "unknown"):
        return results

    aid_str = str(appid).strip()

    def _worker_steamdb_cache():
        try:
            from core.steamdb_scraper import SteamDBBuildsCache
            cache = SteamDBBuildsCache()
            aid_int = int(aid_str) if aid_str.isdigit() else 0
            if aid_int > 0:
                cached_builds = cache.get_builds(aid_int) or []
                if cached_builds:
                    latest = cached_builds[0]
                    mfs = {}
                    for did, dinfo in (latest.get("depots") or {}).items():
                        if isinstance(dinfo, dict) and dinfo.get("manifest_id"):
                            mfs[str(did)] = str(dinfo["manifest_id"])
                    return {
                        "live_buildid": str(latest.get("buildid") or "").strip(),
                        "game_name": "",
                        "live_manifests": mfs,
                    }
        except Exception as e:
            logger.debug(f"[ParallelRace] SteamDB cache error for App {aid_str}: {e}")
        return {}

    def _worker_steam_pics():
        try:
            from core.steam_api import get_depot_info_from_api
            pics = get_depot_info_from_api(aid_str, access_token=access_token)
            if pics:
                mfs = {}
                for did, dinfo in pics.get("depots", {}).items():
                    if isinstance(dinfo, dict):
                        manifests = dinfo.get("manifests", {})
                        if isinstance(manifests, dict) and "public" in manifests:
                            pub = manifests["public"]
                            gid = pub.get("gid") if isinstance(pub, dict) else str(pub)
                            if gid:
                                mfs[str(did)] = str(gid)
                return {
                    "live_buildid": str(pics.get("buildid") or "").strip(),
                    "game_name": pics.get("name") or "",
                    "live_manifests": mfs,
                }
        except Exception as e:
            logger.debug(f"[ParallelRace] Steam PICS error for App {aid_str}: {e}")
        return {}

    def _worker_steamcmd():
        try:
            import requests
            r = requests.get(f"https://api.steamcmd.net/v1/info/{aid_str}", timeout=2.5)
            if r.status_code == 200:
                data = r.json().get("data", {}).get(aid_str, {})
                c_name = data.get("common", {}).get("name", "")
                depots = data.get("depots", {})
                b_public = depots.get("branches", {}).get("public", {})
                b_id = str(b_public.get("buildid", "")).strip()
                mfs = {}
                for did, dinfo in depots.items():
                    if isinstance(dinfo, dict) and "manifests" in dinfo:
                        pub = dinfo["manifests"].get("public")
                        gid = pub.get("gid") if isinstance(pub, dict) else str(pub)
                        if gid:
                            mfs[str(did)] = str(gid)
                return {
                    "live_buildid": b_id,
                    "game_name": c_name,
                    "live_manifests": mfs,
                }
        except Exception as e:
            logger.debug(f"[ParallelRace] SteamCMD error for App {aid_str}: {e}")
        return {}

    def _worker_hubcap():
        try:
            from core import morrenus_api
            contents = morrenus_api.get_manifest_contents(aid_str)
            if isinstance(contents, dict):
                m_map = contents.get("manifest_map", {})
                return {
                    "live_buildid": "",
                    "game_name": "",
                    "live_manifests": {str(k): str(v) for k, v in m_map.items()},
                }
        except Exception as e:
            logger.debug(f"[ParallelRace] Hubcap error for App {aid_str}: {e}")
        return {}

    f_sdb = _RACE_EXECUTOR.submit(_worker_steamdb_cache)
    f_pics = _RACE_EXECUTOR.submit(_worker_steam_pics)
    f_cmd = _RACE_EXECUTOR.submit(_worker_steamcmd)
    f_hub = _RACE_EXECUTOR.submit(_worker_hubcap)
    future_map = {f_sdb: "SteamDB Cache", f_pics: "Steam PICS", f_cmd: "SteamCMD", f_hub: "Hubcap"}

    try:
        for fut in concurrent.futures.as_completed(future_map.keys(), timeout=timeout):
            src = future_map[fut]
            try:
                res = fut.result()
                if res:
                    if res.get("live_buildid") and not results["live_buildid"]:
                        results["live_buildid"] = res["live_buildid"]
                        results["winner"] = src
                        logger.info(f"[ParallelRace] {src} won the race for App {aid_str} (Live Build: {results['live_buildid']})")
                    if res.get("game_name") and (not results["game_name"] or results["game_name"].startswith("App ")):
                        results["game_name"] = res["game_name"]
                    # Manifests come from the WINNING source only, unless the
                    # winner supplied none (e.g. a buildid-only SteamCMD hit).
                    # Sources without a buildid (Hubcap maps) cannot win, so
                    # adopt them only when no winner has produced a map yet;
                    # never merge maps from different builds into one set.
                    if res.get("live_manifests") and (
                        results.get("winner") == src or not results["live_manifests"]
                    ):
                        results["live_manifests"] = dict(res["live_manifests"])
                    if results["live_buildid"] and results["game_name"] and not results["game_name"].startswith("App "):
                        break
            except Exception as ex:
                logger.debug(f"[ParallelRace] {src} exception: {ex}")
    except concurrent.futures.TimeoutError:
        logger.debug(f"[ParallelRace] Race completed via timeout barrier for App {aid_str}")

    # If Steam PICS did not win the initial race, keep checking it in the background
    # to reconcile whether SteamCMD provided stale info
    if results.get("winner") != "Steam PICS":
        def _on_pics_completed(fut):
            try:
                pics_res = fut.result()
                if pics_res and pics_res.get("live_buildid"):
                    pics_bid = str(pics_res["live_buildid"]).strip()
                    old_bid = str(results.get("live_buildid") or "").strip()
                    if pics_bid and pics_bid != old_bid:
                        logger.warning(
                            f"[ParallelRace] Steam PICS ground truth corrected stale {results.get('winner', 'data')} "
                            f"for App {aid_str}: {old_bid} -> {pics_bid}"
                        )
                        results["live_buildid"] = pics_bid
                        if pics_res.get("game_name"):
                            results["game_name"] = pics_res["game_name"]
                        # NOTE: PICS manifests are deliberately NOT merged
                        # here — the winner's set stays coherent; the callback
                        # below lets the caller refetch if it wants PICS data.
                        results["winner"] = "Steam PICS (ground truth)"
                    else:
                        logger.info(
                            f"[ParallelRace] Steam PICS confirmed {results.get('winner')} data "
                            f"(Build {pics_bid}) as ground truth for App {aid_str}"
                        )
                    results["verified_by_pics"] = True
                    if on_pics_verified:
                        try:
                            on_pics_verified(pics_res)
                        except Exception as _cb_err:
                            logger.debug(f"[ParallelRace] on_pics_verified callback error: {_cb_err}")
            except Exception as _p_err:
                logger.debug(f"[ParallelRace] Background Steam PICS truth check error for App {aid_str}: {_p_err}")

        f_pics.add_done_callback(_on_pics_completed)
    else:
        results["verified_by_pics"] = True

    return results

