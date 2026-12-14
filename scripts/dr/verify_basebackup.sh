#!/usr/bin/env bash
set -Eeuo pipefail
file="${1:?Usage: verify_basebackup.sh basebackup.tar.gz}"
test -s "$file"
sha256sum --check "$file.sha256"
tar -tzf "$file" >/dev/null
echo 'Base backup checksum and tar catalog: PASS'
