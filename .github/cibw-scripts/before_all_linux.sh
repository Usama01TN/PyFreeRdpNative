#!/usr/bin/env bash
# CIBW_BEFORE_ALL hook for Linux wheels (manylinux + musllinux).
#
# Runs ONCE per architecture before any wheel build, inside the
# manylinux_2_28_* or musllinux_1_2_* container. Responsibilities:
#
#   1. Install the build toolchain + FreeRDP dependencies.
#   2. Resolve the pinned FreeRDP version.
#   3. Clone, configure, build, and install FreeRDP into a prefix.
#   4. Stage the built libraries into pyfreerdpnative/_libs/ where setup.py's
#      package_data globs will pick them up at wheel-build time.
#
# Note: each unique (Python version × architecture) combo gets a fresh
# container. CIBW_BEFORE_ALL runs once per arch, BEFORE the per-Python
# build loop. The libs we stage are reused across all Python versions
# of the same architecture.
set -euo pipefail

PROJECT_DIR="${1:-$(pwd)}"
LIBS_DIR="${PROJECT_DIR}/pyfreerdpnative/_libs"
echo "[before_all_linux] PROJECT_DIR=${PROJECT_DIR}"
echo "[before_all_linux] LIBS_DIR=${LIBS_DIR}"

# Detect distro inside the container.
if [ -f /etc/alpine-release ]; then
  DISTRO=alpine
elif [ -f /etc/redhat-release ]; then
  DISTRO=rhel
else
  echo "::warning::unrecognized base image; trying RHEL-style packages"
  DISTRO=rhel
fi
echo "[before_all_linux] DISTRO=${DISTRO}"

# --- 1. Install build deps --------------------------------------------------

if [ "${DISTRO}" = "alpine" ]; then
  apk add --no-cache \
    cmake ninja git pkgconfig \
    gcc g++ make musl-dev \
    openssl-dev openssl-libs-static \
    zlib-dev zlib-static \
    libpng-dev libjpeg-turbo-dev \
    linux-headers alsa-lib-dev cjson-dev krb5-dev icu-dev cups-dev \
    pcsc-lite-dev opensc libusb-dev v4l-utils-dev glib-dev json-glib-dev \
    util-linux-dev meson patchelf python3 binutils \
    cairo-dev \
    curl-dev \
    bash
else
  dnf install -y epel-release dnf-plugins-core
  dnf config-manager --set-enabled crb || dnf config-manager --set-enabled powertools
  dnf install -y --setopt=tsflags=nodocs \
    cmake ninja-build git pkgconfig \
    gcc gcc-c++ make \
    openssl-devel \
    zlib-devel \
    libpng-devel libjpeg-turbo-devel \
    krb5-devel libicu-devel alsa-lib-devel cups-devel pcsc-lite-devel opensc \
    glib2-devel json-glib-devel libuuid-devel libusbx-devel kernel-headers \
    cjson-devel patchelf binutils \
    cairo-devel \
    libcurl-devel
  export PATH="/opt/python/cp312-cp312/bin:$PATH"
  python3 -m pip install "meson>=1.2" "ninja>=1.11"
fi

ref=$(bash "$PROJECT_DIR/.github/cibw-scripts/get_freerdp_version.sh")
python3 "$PROJECT_DIR/scripts/build_deps.py" --target host --profile minimal --edition standard
python3 "$PROJECT_DIR/scripts/build_freerdp.py" --target host --ref "$ref" \
  --profile minimal --edition standard --prefix /tmp/freerdp-prefix
