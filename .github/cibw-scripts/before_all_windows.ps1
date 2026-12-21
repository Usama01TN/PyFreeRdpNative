# CIBW_BEFORE_ALL hook for Windows wheels (x64).
#
# Runs natively on the windows-latest runner. Uses vcpkg to obtain
# OpenSSL etc., then builds FreeRDP from source against the vcpkg
# triplet so the resulting DLLs have stable, well-known dependencies.
# `delvewheel` then bundles them into the wheel.

$ErrorActionPreference = "Stop"

$PROJECT_DIR = if ($args[0]) { $args[0] } else { (Get-Location).Path }
$LIBS_DIR = Join-Path $PROJECT_DIR "pyfreerdpnative/_libs"
Write-Host "[before_all_windows] PROJECT_DIR=$PROJECT_DIR"

# --- 1. vcpkg deps ---------------------------------------------------------

# vcpkg is preinstalled on GitHub windows-latest runners at
# C:\vcpkg. The VCPKG_INSTALLATION_ROOT env var points to it.
$vcpkg = Join-Path $env:VCPKG_INSTALLATION_ROOT "vcpkg.exe"
if (-not (Test-Path $vcpkg)) {
    Write-Error "vcpkg not found at $vcpkg"
    exit 1
}

# Use GitHub Actions binary cache to keep cold-build time tolerable
# (~40 min -> ~3 min on warm cache).
$env:VCPKG_BINARY_SOURCES = "clear;x-gha,readwrite"

$ref = if ($env:PYFREERDP_FREERDP_REF) { $env:PYFREERDP_FREERDP_REF } else { "3.35.0" }
$prefix = Join-Path $env:TEMP "freerdp-prefix"
$deps = Join-Path $PROJECT_DIR "build/deps/windows-x64-standard"

& python "$PROJECT_DIR/scripts/build_deps.py" --arch x64 --profile minimal --edition standard --prefix "$deps"
if ($LASTEXITCODE -ne 0) { throw "vcpkg dependency build failed" }

& python "$PROJECT_DIR/scripts/build_freerdp.py" --ref "$ref" --arch x64 --profile minimal --edition standard --deps-prefix "$deps" --prefix "$prefix"
if ($LASTEXITCODE -ne 0) { throw "FreeRDP build failed" }

if ($env:GITHUB_ENV) {
    Add-Content -Path $env:GITHUB_ENV -Value "FREERDP_BIN_DIR=$prefix\bin"
    Add-Content -Path $env:GITHUB_ENV -Value "VCPKG_BIN_DIR=$deps\bin"
}
