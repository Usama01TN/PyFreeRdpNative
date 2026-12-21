#!/usr/bin/env bash
# CIBW_BEFORE_ALL hook for macOS wheels (x86_64 + arm64).
#
# Runs natively on the macos-13 (Intel) or macos-14 (Apple Silicon)
# runner. Builds FreeRDP from source linked against Homebrew's OpenSSL,
# then stages the resulting .dylib files for `delocate` to bundle.
set -euo pipefail

PROJECT_DIR="${1:-$(pwd)}"
LIBS_DIR="${PROJECT_DIR}/pyfreerdpnative/_libs"
echo "[before_all_macos] PROJECT_DIR=${PROJECT_DIR}"
echo "[before_all_macos] arch=$(uname -m)"

# --- 1. Install build deps via brew ----------------------------------------

# brew is preinstalled on GitHub macOS runners. We avoid `brew install
# freerdp` because (a) we want a controlled version and (b) we want to
# disable the optional codec deps, which the homebrew formula enables.
brew update >/dev/null
brew install cmake ninja pkg-config openssl@3 libpng jpeg-turbo krb5 uriparser opensc cjson

# Locate openssl@3 so cmake can find it. Apple Silicon brew uses
# /opt/homebrew, Intel uses /usr/local.
OPENSSL_PREFIX="$(brew --prefix openssl@3)"
echo "[before_all_macos] OPENSSL_PREFIX=${OPENSSL_PREFIX}"

ref=$(bash "$PROJECT_DIR/.github/cibw-scripts/get_freerdp_version.sh")
export OPENSSL_ROOT_DIR="$OPENSSL_PREFIX"
python3 "$PROJECT_DIR/scripts/build_freerdp.py" --target host --ref "$ref" \
  --profile minimal --edition standard --prefix /tmp/freerdp-prefix
