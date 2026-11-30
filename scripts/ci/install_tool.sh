#!/usr/bin/env bash
# Download a pinned release archive, verify its SHA-256 and put the binary on PATH.
# Usage: install_tool.sh <name> <url> <sha256>
set -euo pipefail

name="$1" url="$2" expected="$3"
dest="${RUNNER_TEMP:-/tmp}/tools"
mkdir -p "$dest"
archive="$dest/$name.tar.gz"

curl --fail --silent --show-error --location --retry 3 --output "$archive" "$url"
echo "$expected  $archive" | sha256sum --check --strict
tar -xzf "$archive" -C "$dest" "$name"
rm -f "$archive"

if [ -n "${GITHUB_PATH:-}" ]; then
  echo "$dest" >> "$GITHUB_PATH"
fi
"$dest/$name" version
