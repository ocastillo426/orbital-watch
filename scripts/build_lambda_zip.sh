#!/usr/bin/env bash
set -euo pipefail

ARCH="${1:-arm64}"
case "$ARCH" in
    arm64) PLATFORM_ARCH="aarch64" ;;
    x86_64) PLATFORM_ARCH="x86_64" ;;
    *) echo "Usage: $0 [arm64|x86_64]" >&2; exit 1 ;;
esac

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

python3 -m pip install \
    --requirement "$REPO_ROOT/requirements-lambda.txt" \
    --target "$BUILD_DIR" \
    --platform "manylinux2014_${PLATFORM_ARCH}" \
    --platform "manylinux_2_28_${PLATFORM_ARCH}" \
    --implementation cp \
    --python-version 3.13 \
    --only-binary=:all:

rsync -a --exclude='__pycache__' "$REPO_ROOT/src/" "$BUILD_DIR/src/"
cd "$REPO_ROOT"
# Remove a previous archive so zip cannot retain obsolete entries.
rm -f orbital_watch_lambda.zip
(
    cd "$BUILD_DIR"
    zip -qr "$REPO_ROOT/orbital_watch_lambda.zip" .
)
du -h orbital_watch_lambda.zip
