#!/usr/bin/env bash
# Build the omega_factor worker binary into src/deps/ for ASSella's
# default download engine path (Settings -> Advanced -> Download Engine).
#
# Usage:
#   scripts/build-omega.sh                # host target release build
#   scripts/build-omega.sh x86_64-unknown-linux-musl
#   scripts/build-omega.sh aarch64-unknown-linux-musl   (needs zig wrappers or native arm64 musl, see src/core/omega_factor/SPIKE.md)
#
# The binary is a build artifact (gitignored): ASSella falls back to
# DepotDownloaderMod whenever no omega_factor binary is found.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${1:-}"

cd "$ROOT"
if [ -n "$TARGET" ]; then
    rustup target add "$TARGET" >/dev/null 2>&1 || true
    cargo build --release --target "$TARGET" --manifest-path src/core/omega_factor/Cargo.toml
    BIN="src/core/omega_factor/target/${TARGET}/release/omega_factor"
    case "$TARGET" in
        aarch64-unknown-linux-musl) OUT="src/deps/omega_factor-aarch64" ;;
        *) OUT="src/deps/omega_factor" ;;
    esac
else
    cargo build --release --manifest-path src/core/omega_factor/Cargo.toml
    BIN="src/core/omega_factor/target/release/omega_factor"
    ARCH="$(uname -m)"
    if [ "$ARCH" = "aarch64" ] || [ "$ARCH" = "arm64" ]; then
        OUT="src/deps/omega_factor-aarch64"
    else
        OUT="src/deps/omega_factor"
    fi
fi

mkdir -p src/deps
cp "$BIN" "$OUT"
chmod +x "$OUT"
echo "built: $OUT ($(du -h "$OUT" | cut -f1))"
"$OUT" --version
