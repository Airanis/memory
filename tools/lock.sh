#!/bin/sh
# Writes the lock file: the exact version and SHA-256 of every package of the image (Python 3.12, Linux).
# Needs uv (https://docs.astral.sh/uv). Versions already locked are kept; to move to the latest: tools/lock.sh --upgrade
set -eu
cd "$(dirname "$0")/.."
UV="uv pip compile --quiet --no-config --python-version 3.12"
lock() {
  out=$1; shift
  $UV --python-platform x86_64-unknown-linux-gnu --generate-hashes --custom-compile-command tools/lock.sh -o "$out" "$@"
  # The same packages on arm64, or stop.
  arm=$($UV --python-platform aarch64-unknown-linux-gnu --no-header --no-annotate -c "$out" "$@" | grep == | sort)
  [ "$arm" = "$(grep -oE '^[^ #]+==[^ ;]+' "$out" | sort)" ] || { echo "$out: arm64 needs other packages" >&2; exit 1; }
}
lock requirements.lock requirements.txt "$@"
