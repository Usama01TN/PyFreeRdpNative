# Native build system

> **FreeRDP 3.35.0.** The generated `pyfreerdpnative/` package is the
> 3.35.0 one. The `bindings-up-to-date` job re-checks it on every push.


> This document covers building the **FreeRDP libraries**. The Python side
> (`pyfreerdpnative/` — bindings generated from the headers) is described in
> [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md); how both are packaged
> and published in [../docs/PUBLISHING.md](../docs/PUBLISHING.md).


`pyfreerdpnative` ships FreeRDP 3 together with the media and USB stack it needs.
Three scripts under `scripts/` build, package and prove it, on every platform,
from pinned sources:

| Step | Script | Produces |
|---|---|---|
| 1 | `build_deps.py` | Target dependencies including uriparser, sso-mib, libusb, OpenH264 and FFmpeg → `build/deps/<label>/` |
| 2 | `build_freerdp.py` | libfreerdp3 / -client3 / -server3 / winpr3 (+ shadow, proxy) with all channels, H.264, DSP audio, USB + camera redirection, and the executables → `pyfreerdpnative/_libs/` |
| 3 | `validate_build.py` | pass/fail report: cold loads, channel symbols, live codec backends, FFmpeg/OpenH264 round trips, libusb, every executable, and a real RDP loopback session |

Everything is driven by `.github/workflows/build-freerdp.yml` (all platforms,
artifacts + optional release) and `ci.yml` (Linux, every push/PR).


Wayland and X11 are **detected**, not required: `build_freerdp.py` checks
`wayland-client`/`wayland-scanner`/`x11` with pkg-config and turns the
matching feature off with a warning when they are absent (FreeRDP's
`uwac/CMakeLists.txt` otherwise treats Wayland as required and
hard-fails, which is what happened on manylinux2014).

## macOS: toolchain

FreeRDP 3.31+ is C23 code (`nullptr` appears in ~270 winpr source files
alone), and Apple clang accepts that only from **Xcode 16**. The workflow's
*Select Xcode* step keeps the runner image's default Xcode when it is already
16+, switches to the newest release Xcode otherwise (betas excluded), and
fails immediately with a clear message if the runner has none - instead of
every file failing to compile. It also exports `CC`, `CXX` and `SDKROOT`, so
the Intel (`macos-15-intel`) and arm64 (`macos-15`) cells build with an
explicitly identical toolchain.

## Linux: two glibc floors

Linux is built four times per profile/edition:

| label | where | wheel tag | installs on |
|---|---|---|---|
| `linux-x86_64`, `linux-aarch64` | ubuntu-24.04 runners | `manylinux_2_39_*` | glibc 2.39+ (Ubuntu 24.04, Fedora 40, Debian 13) |
| `linux-x86_64-glibc234`, `linux-aarch64-glibc234` | `quay.io/pypa/manylinux_2_34_*` container | `manylinux_2_34_*` | glibc 2.34+ (RHEL/Alma 9, Debian 12, Ubuntu 22.04) |
| `linux-x86_64-glibc228`, `linux-aarch64-glibc228` | `quay.io/pypa/manylinux_2_28_*` container | `manylinux_2_28_*` | glibc 2.28+ (RHEL/Alma 8, Ubuntu 18.04+, Debian 10+, SLES 15) |
| (separate `linux-legacy` job) | `docker run quay.io/pypa/manylinux2014_x86_64` | `manylinux2014_*` | glibc 2.17 - **disabled**, not buildable for FreeRDP 3.31 (see below) |

glibc 2.17 cannot use a job-level `container:`. Every GitHub JS action
(checkout, setup-python, cache, upload-artifact) runs on Node, and Node 20+
needs glibc >= 2.28 - inside a CentOS 7 image they abort with
`version GLIBC_2.28 not found`. The `linux-legacy` job therefore stays on the
runner, where the actions work, and puts only the build inside the image via
`docker run`. **This floor does not work with FreeRDP 3.31 and is disabled.** Two blockers,
both from build logs: the sources use the C23 keyword `nullptr` (needs GCC 13+
/ clang 16+, while CentOS 7 tops out at devtoolset-11), and CentOS 7 ships
OpenSSL 1.0.2 whereas FreeRDP calls 1.1.0+ APIs. `manylinux_2_28` is the
lowest floor FreeRDP 3.31 can target. The job is kept for the day those
requirements change; set `LEGACY_LINUX: yes` to try it.

Inside the image it writes explicit `vault.centos.org` repositories (CentOS 7
is EOL; the stock repo files carry only a dead mirrorlist) and installs
**devtoolset-11**: GCC 10, the image default, rejects FreeRDP 3.31's
`_Pragma()` use in `winpr/platform.h`. devtoolset was only ever published for
x86_64, which is why this floor is x86_64-only. It is **enabled by default** but marked `continue-on-error`: the image is
end-of-life, so if it breaks the other three floors still publish. Set
`LEGACY_LINUX: no` in the workflow env to skip it entirely.

Not covered: musl systems (Alpine) need `musllinux` wheels from an Alpine
toolchain.

pip installs the highest tag a system satisfies, so a modern machine still
gets the 2.39 wheel and older distributions fall back to 2.34. The container
cells run as root with `dnf` instead of `apt`, use the image's CPython
(`/opt/python/cp312-cp312/bin`, so `actions/setup-python` is skipped), and
keep a separate dependency cache so a glibc-2.39 prefix is never reused for
a 2.34 build.

## Mobile applications (aFreeRDP APK / iFreeRDP.app)

Separate from the library matrix, two targets build FreeRDP's own mobile
clients. Both are **self-contained super-builds**: their Gradle/CMake projects
compile FreeRDP *and* every dependency (OpenSSL, FFmpeg, OpenH264, cJSON,
opus, jpeg, png, webp, uriparser) from source, so they ignore
`build/deps/` and `pyfreerdpnative/_libs` entirely — and take up to an hour each.

```bash
# aFreeRDP APK  (needs a JDK and ANDROID_HOME; the NDK comes from the SDK
# manager at the version client/Android/Studio/build.gradle asks for)
python scripts/build_freerdp.py --target android-apk --ref 3.35.0
#   -> build/android-apk/*.apk   (per-ABI splits + a universal APK)

# iFreeRDP app  (macOS + Xcode)
python scripts/build_freerdp.py --target ios-app --ios-platform OS64
#   -> build/ios-app/OS64/iFreeRDP.app
```

The APK is built for four ABIs by default — `armeabi-v7a`, `arm64-v8a`,
`x86`, `x86_64` — producing one APK per ABI plus a universal APK that runs on
any of them. `--apk-abis` narrows or extends that list (`all` adds `riscv64`);
each ABI is a full native build of FreeRDP + OpenSSL + FFmpeg + OpenH264, so
the list drives the build time. Note `--abi` is the *library* build's
single-ABI switch and does not apply here.

Other options: `--apk-build-type Debug` builds the debug variant, `--ios-platform SIMULATORARM64` targets the simulator, and
`--sign-ios-app` lets Xcode sign the bundle (needs a provisioning profile).

The iOS bundle is **unsigned by default** so it builds on a runner with no
signing identity; sign it before installing on a device. In FreeRDP 3.28+ the
iOS client is a standalone project — there is no `WITH_CLIENT_IOS` option any
more, which is why this is its own target rather than a library-build flag.

In CI both run as the `android-apk` and `ios-app` jobs, controlled by the
`mobile_apps` dispatch input (on by default).

## Editions (media stack)

Pass the same `--edition` to `build_deps.py` and `build_freerdp.py`. The
workflow's `editions` input accepts any single edition below. Its default
`all` keeps the original four editions and excludes `media-gpl`.

| Edition | Media dependencies | H.264 | Audio DSP | Camera client sources |
|---|---|---|---|---|
| `standard` | Platform libraries | Platform-specific | Built-in | Native |
| `ffmpeg` | FFmpeg + libusb | FFmpeg decode | + AAC, Opus | Native + movie |
| `openh264` | OpenH264 + libusb | Encode and decode | Built-in | Native |
| `media` | FFmpeg with OpenH264 + libusb | Encode and decode | + AAC, Opus | Native + movie |
| `media-gpl` | GPL FFmpeg + x264 + OpenH264 + libusb | x264 software encode, native/OpenH264/FFmpeg decode | + AAC, Opus | Native + movie |

See [Channels](#channels) for native sources and platform exceptions.
USB device redirection requires libusb in the target prefix and is skipped on iOS.
Linux standard builds can use the distro's libusb for V4L camera support.

Dependency prefixes are per edition: `build/deps/<platform>-<edition>`. The
validator adapts to the edition: for `ffmpeg` it expects an H.264 *decoder*
context but no encoder and round-trips MJPEG + AAC; for `openh264` it encodes
with `h264enc` and decodes with `h264dec`; for `media` it does both.

Artifacts are named `freerdp-<ref>-<platform>-<profile>-<edition>`.

### Building with x264

Select **media-gpl** under **editions** in a manual **build-freerdp** run.
For a local desktop build, start with a clean staging directory and run
the following commands from the repository root.

```sh
python scripts/build_deps.py --profile full --edition media-gpl
python scripts/build_freerdp.py --profile full --edition media-gpl
python scripts/validate_build.py --profile full --edition media-gpl --executables --require-modules
```

For libraries only, use `--profile minimal` throughout and omit `--executables`.
Keep the edition-specific dependency prefix and save each completed `_libs`
directory separately before switching editions. The build rejects mixed
prefixes and staging directories.

FreeRDP 3.35.0 uses its FFmpeg video backend for x264. The opt-in build
selects `libx264` by name for software H.264 compression. Hardware requests
and decoder selection follow FreeRDP's normal order. Desktop validation
checks that FFmpeg registers the encoder, loads the staged x264 library
and verifies an x264 keyframe produced through FreeRDP itself.

| Platform | How the x264 edition is built |
|---|---|
| Linux and macOS | The source build verifies a pinned x264 archive and stages its shared library alongside FFmpeg. |
| Windows | Use the default Windows 10+ target and dynamic CRT. The pinned vcpkg manifest adds `ffmpeg[gpl,x264]` and ships the x264 DLL. |
| Android | Use the same `--target android --abi <abi>` for both build steps. Each NDK build stages `libx264.so` for its ABI. |
| iOS | Use `--target ios --ios-platform OS64` for both steps. Device dylibs embed x264. With `--ios-static`, link the supplied `libx264.a` after `libavcodec.a`. The simulator remains standard-only. |

Mobile builds keep FreeRDP's direct OpenH264 backend. The separate
`android-apk` and `ios-app` upstream app builds do not consume editions.
See [Publishing](../docs/PUBLISHING.md#publishing-the-x264-edition) for
package names and distribution requirements.

## Two profiles, built independently

| | `minimal` | `full` |
|---|---|---|
| Purpose | Library package | Libraries, servers and desktop tools |
| Libraries | WinPR, FreeRDP core, client, server and selected dependencies | Adds the proxy, shadow and helper libraries where supported |
| Channels | All platform defaults with an available backend | Same selection rules |
| Media | Selected by edition | Selected by edition |
| Executables | None by default | Platform clients, sample tools, proxy, shadow, codec tools where available |
| Build type | `MinSizeRel`, stripped, one SONAME file per library | `Release`, development names kept |

Each build repopulates `pyfreerdpnative/_libs`. Build the profile you want to
ship last. Run both scripts with the same edition and profile.

`--profile full` defaults to `--edition media` and implies `--with-executables`;
`--profile minimal` defaults to `--edition standard`. Any profile can be paired
with any edition. On Windows every edition consumes a vcpkg prefix (at least
OpenSSL/zlib/cJSON/uriparser); media activation is driven by what the prefix actually
contains, and the script refuses a prefix that does not match the edition.

### What "full" means per platform

Facts from FreeRDP's own CMake (`server/CMakeLists.txt`, upstream CI presets),
encoded once in `FULL_PLATFORM` in `build_freerdp.py`:

| Platform | shadow server | proxy | sample server | winpr tools | client executables |
|---|---|---|---|---|---|
| Linux | yes (X11 and optional Mutter) | yes | yes | yes | xfreerdp, wlfreerdp, sdl-freerdp (if SDL3) |
| macOS | **no** - upstream: "Mac shadow server implementation no longer compiles" | yes | yes | yes | sdl-freerdp (brew sdl3 + sdl3_ttf) |
| Windows | **on by default** (DXGI capture; upstream marks it unmaintained). Disable with `--no-windows-shadow` / untick the `windows_shadow` dispatch input | yes | yes | yes | wfreerdp, sdl-freerdp (vcpkg sdl3 + sdl3-ttf) |
| Android | no | no | no | no | none (libraries only; media + channels included) |
| iOS | no | no | no | no | none (shared or static libraries, no USB host API) |

## Quick start (Linux / macOS)

```bash
# Debian/Ubuntu with a C23 compiler
sudo apt-get install -y build-essential cmake ninja-build git pkg-config nasm patchelf \
    libssl-dev zlib1g-dev libkrb5-dev libcjson-dev libicu-dev libudev-dev libv4l-dev \
    libusb-1.0-0-dev linux-libc-dev libcups2-dev libpcsclite-dev opensc-pkcs11 \
    libglib2.0-dev libjson-glib-dev uuid-dev meson libpam0g-dev \
    libx11-dev libxext-dev libxrandr-dev libxinerama-dev libxfixes-dev libxcursor-dev \
    libxi-dev libxv-dev libxkbfile-dev libxkbcommon-dev libwayland-dev wayland-protocols \
    libasound2-dev libpng-dev libjpeg-dev libcairo2-dev xvfb xauth

# Optional Linux Mutter shadow backend
sudo apt-get install -y libsystemd-dev libpipewire-0.3-dev libei-dev

# On macOS use Homebrew for the toolchain and libraries
# brew install cmake ninja pkg-config nasm openssl@3 cjson krb5 opensc uriparser sdl3 sdl3_ttf

# Library build
python scripts/build_deps.py --profile minimal --edition standard
python scripts/build_freerdp.py --profile minimal --edition standard
python scripts/validate_build.py --profile minimal --edition standard --require-modules

# Full media build
python scripts/build_deps.py --profile full --edition media
python scripts/build_freerdp.py --profile full --edition media
python scripts/validate_build.py --profile full --edition media --media --executables --require-modules
```

For a local Linux TLS session add `--loopback`. Use `--headless` together
with `--loopback` to exercise the sample client without a display. Add
`--no-usb` on hosts without a USB bus. The loader still checks the staged
libraries. The media loopback opens a generated H.264 clip via RDPECAM.

## What ends up in the package

`pyfreerdpnative/_libs/` contains the native libraries, runtime-loaded
providers and, for full builds, executables and proxy modules. Linux uses
`$ORIGIN` and macOS uses loader-relative install names. Keep the whole
directory together when moving a build.

| Feature | Linux | macOS | Windows | Android / iOS |
|---|---|---|---|---|
| URI parsing | Pinned uriparser | Homebrew | vcpkg | Target-built uriparser |
| Kerberos | MIT krb5 | Homebrew MIT krb5 when installed | Native SSPI | Disabled |
| Microsoft identity broker | sso-mib shared library | — | — | — |
| Smart cards | pcsc-lite, OpenSC PKCS#11 | PCSC framework, OpenSC PKCS#11 | Native WinSCard | No desktop providers |
| Printing | CUPS | System CUPS | Win32 spooler | Disabled |
| OSS playback and capture | Kernel soundcard headers | — | — | — |

Linux builds pin uriparser 1.0.3 and sso-mib 0.6.0. The builder stages
the linked runtime libraries and explicitly copies the dynamically loaded
OpenSC and pcsc-lite providers. System frameworks, kernel APIs and Windows
OS DLLs stay on the host. OSS uses the sound device API directly. A running
PC/SC service, a print queue or an identity broker may be needed at runtime.
The package does not provision host services or credentials.

### Channels

The build links channels into the FreeRDP libraries. Use `--list-channels`
with the selected target and edition, then `--enable-channel NAME` or
`--disable-channel NAME` for overrides. The builder checks the resulting
CMake cache and generated addin table. It skips missing client implementations
when building older checkouts and preserves available server implementations.

* `rdpeci` is Core Input. The CLI accepts the release-note spelling `rdeci`.
* `rdpemsc` enables mouse cursor updates on the client and server.
* `rdaccess` relays NVDA speech and braille over a Unix socket. The build
  enables it on Linux, macOS, Android and iOS.
* `rdpecam` server support is independent of capture libraries. The client
  needs a usable source from the table below.

| Platform | Native source | Other sources |
|---|---|---|
| Linux | V4L with kernel headers and libusb | FFmpeg movie or GStreamer |
| macOS | AVFoundation | FFmpeg movie or GStreamer |
| Windows | No native capture backend in the tag | FFmpeg movie or GStreamer |
| Android | Camera2, API 24+ | FFmpeg movie |
| iOS | AVFoundation | FFmpeg movie |

The movie backend plays a file. On Windows use the `media`, `media-gpl` or `ffmpeg`
edition for file playback. Live capture requires a target GStreamer SDK
with the core, app and video libraries and suitable runtime plugins. Place
the SDK's pkg-config files in the target prefix. Desktop Linux can also
use system GStreamer when no other source is available. See
[virtual channels](../docs/CHANNELS.md) for runtime selection and
[mobile builds](../docs/MOBILE.md) for app permissions.

### Optional FreeRDP 3.35 features

Full desktop builds select UDP multitransport and its server half together.
SDL3 with SDL3_ttf enables SDL audio. On Linux, Mutter shadow capture needs
libsystemd, PipeWire and libei 1.1 or newer. Unix desktop builds enable
experimental AV2 when a compatible decoder is available. Windows clipboard
builds include OLE file transfer.

To include the optional per-user `lsa4posix` daemon and CLI, add
`--enable-channel rdpear` to the full Linux build with MIT Kerberos installed.
This enables the in-process fallback when the daemon is unavailable. Building
the tools does not start a service.

### Media

* **OpenH264** provides FreeRDP's H.264 encoder/decoder (`WITH_OPENH264`)
  and FFmpeg's `libopenh264` encoder on desktop.
* **x264** is enabled only by `media-gpl`. It adds `--enable-gpl`,
  `--enable-libx264` and `--enable-encoder=libx264` to the FFmpeg source build.
* **FFmpeg** provides H.264/MJPEG decode, the AAC/Opus DSP path
  (`WITH_DSP_FFMPEG`), pixel conversion (`WITH_SWSCALE`) and the `ffmpeg` /
  `ffprobe` tools. The `ffmpeg` and `media` builds stay LGPL. The source
  build selects components via `FFMPEG_COMPONENTS` in `build_deps.py`.
* **libusb** backs the `urbdrc` channel and `rdpecam`'s V4L backend.

## Per-platform notes

| Target | How deps are built | Library type |
|---|---|---|
| Linux x86_64 / aarch64 | source (autotools/make) | shared |
| macOS arm64 / x86_64 | source; `@rpath` install names; SDL3 via Homebrew | shared |
| Windows x64 / x86 / arm64 | vcpkg manifest (`scripts/vcpkg.json`: core + `media` + `sdl` features, pinned baseline); x86 + arm64 cross-compiled with `-A Win32` / `-A ARM64` | shared |
| Android arm64-v8a / armeabi-v7a / x86_64 / x86 | NDK cross; OpenSSL cross-built in the workflow; LTO off (NDK `--fatal-warnings`); OpenH264 x86 built with `ENABLEPIC=Yes` | shared |
| iOS OS64 (device, both profiles) / SIMULATORARM64 (minimal only) | **shared `.dylib` by default** (embed in a signed app bundle / framework, loadable with dlopen or ctypes); `--ios-static` for `.a` archives; media deps are linked into the dylibs; libusb skipped (no USB host API); OpenH264/FFmpeg build for the device SDK only | shared |

`build_freerdp.py --arch {x64,x86,arm64}` selects the Windows target;
`--ios-platform` and `--abi` select mobile targets. `--deps-prefix auto`
resolves to `build/deps/<label>` for the current target.

## AAD / Entra ID login helpers

FreeRDP 3.33 signs in to Azure AD (Entra ID) through an **out-of-process
helper**: a small program that shows the Microsoft login page and reports the
redirect back over a JSON-RPC pipe pair (FreeRDP's
`client/common/aad-helper-protocol.md`). It replaces 3.32's in-process
`WITH_WEBVIEW`, which no longer exists. Both helpers are built in the **full**
profile when their browser engine is found, and need winpr's JSON support:

| Helper | CMake option | Browser engine | Build dependency |
|---|---|---|---|
| `freerdp-webview-aad-helper` | `WITH_WEBVIEW_AAD_AUTH_HELPER` | WebKitGTK (Linux), WKWebView (macOS), Edge WebView2 (Windows) | Linux: `libwebkit2gtk-4.1-dev` (or 4.0) + GTK 3; the `webview` library is fetched at configure time (network) |
| `freerdp-qt-aad-helper` | `WITH_QT_AAD_AUTH_HELPER` | Qt 6 WebEngine | a Qt 6 with WebEngineWidgets: `--qt-prefix`, `QT_ROOT_DIR`, `Qt6_DIR` or a system Qt |

Switches: `--with-webview` / `--no-webview`, `--with-qt-aad` / `--no-qt-aad`,
`--qt-prefix DIR`. The build log says why each helper is on or off.

The helpers are staged into `_libs/` **last and without a dependency walk**:
they load winpr from their own directory (`$ORIGIN`, `@executable_path`, the
executable's folder on Windows) and their browser engine from the system - a
bundled WebKit or Qt WebEngine would add hundreds of MB. `aad_helpers.json`
lists what was staged and the Qt version the Qt helper was built against.

At run time, `pyfreerdpnative.aad` finds them (FreeRDP's own autodetection looks
next to `python.exe`) and, for the Qt helper, a Qt WebEngine at least as new as
that version: an installed `PySide6-WebEngine` or `PyQt6-WebEngine-Qt6` (Qt
WebEngine is a separate package of both since Qt 6.12/6.140), else the system's.
On Linux under X11, Qt 6.5+ also needs the system's `libxcb-cursor0`.
CI builds the Qt helper against Qt 6.5 LTS (aqtinstall): Qt 6 is binary
compatible upwards, so it runs with any newer Qt 6. Verified: a helper built
against Qt 6.4.2 passes FreeRDP's protocol test on PySide6's Qt 6.12 /
Qt WebEngine 6.140.

Build details that keep this working (each was a CI failure):

* A downloaded Qt's location (`PYFREERDPNATIVE_QT_PREFIX`) is put on
  `CMAKE_PREFIX_PATH` **inside the Qt helper's directory only** (a patch to its
  CMakeLists; CMake directory scope keeps it from everything else). Both global
  choices failed: on the global `CMAKE_PREFIX_PATH`, FindICU took Qt's bundled
  `libicu*.so.56` with the system's ICU headers and libwinpr3 failed to load
  (`undefined symbol u_errorName_74`); as `Qt6_DIR`, Qt could not find its
  `Qt6CoreTools`-style packages (they are looked up through the prefix path),
  so Qt 6 was "not found" and FreeRDP fell back to a required Qt 5.
* **Qt is not bundled** - its WebEngine runtime is ~150 MB compressed per
  wheel (204 MB for `libQt6WebEngineCore.so.6` alone), beyond PyPI's 100 MB
  file limit. Users get it with `pip install "pyfreerdpnative[qt-aad]"` (the
  official `PySide6-WebEngine` wheels), the system's Qt 6 WebEngine, or a Qt
  installation named by `PYFREERDP_QT_DIR`; `pyfreerdpnative.aad` hands the
  helper that Qt. `validate_build.py` checks the helper against the Qt it was
  built with (`QT_ROOT_DIR` in CI, looked up exactly like `PYFREERDP_QT_DIR`):
  every Qt library must resolve, and a named Qt that is unusable fails.
  On Linux, Qt WebEngine also needs the system's **NSS/NSPR** (`libnss3`,
  `libsmime3`, `libnssutil3`, `libnspr4`; Chromium's certificate handling) -
  not part of Qt, and not bundled by Qt's own wheels either. CI installs
  `nss nspr` in the manylinux containers; `pyfreerdpnative.aad` reports a
  missing NSS (and, under X11, `libxcb-cursor0`) instead of starting a helper
  that cannot run.
* The Qt helper is **optional**: with no usable Qt it is skipped with a CMake
  warning that gives the reason, and the rest of FreeRDP builds.
* Qt's AUTOMOC needs **Ninja 1.10+**; with an older one (AlmaLinux 8 ships
  1.8.2) the build uses CMake's default generator. CI installs a current Ninja
  in the manylinux containers.
* Upstream bugs patched in the fetched tree (`patch_source_tree`):
  winpr's `wtypes.h` picked the opposite `BOOL` of Objective-C's when `objc.h`
  came first (the macOS webview helper failed with *typedef redefinition*), and
  the webview helper did not link the thread library glibc < 2.34 needs.
* FreeRDP 3.33's **VideoToolbox** backend encodes H.264 on macOS in every
  edition; `validate_build.py` expects an encoder whenever libfreerdp3 links
  that framework.

Known upstream issue (FreeRDP 3.33.0, WebKitGTK): restoring the browser's own
User-Agent after an override *within one helper process* is racy. PyFreeRdpApp
starts one helper per connection, so it never takes that path.

## Kerberos

Kerberos authentication (NLA with a domain account, SSO) goes through winpr's
SSPI layer. Whether and how it is available is decided per platform, from
FreeRDP's own support matrix, in `krb5_options()` in `build_freerdp.py`:

| Platform | Kerberos | Source | Ships in package |
|---|---|---|---|
| Linux (both profiles) | **on** with development headers | MIT krb5 | Linked runtime libraries bundled into `_libs` |
| Windows (both) | **on** | Native SSPI | System libraries |
| macOS | **auto** | Homebrew MIT krb5, required with `--with-krb5` | Linked Homebrew dylibs bundled |
| Android, iOS | **off** | upstream CI sets `WITH_KRB5=OFF`; no supported krb5 build | — |

Full on Linux **requires** krb5 (`libkrb5-dev` / `krb5-devel`) and fails with a
clear message otherwise; minimal falls back to `WITH_KRB5=OFF` with a loud
warning. `--without-krb5` disables it anywhere. After configure the script
re-reads `CMakeCache.txt` and fails if `WITH_KRB5` didn't resolve as intended.

`validate_build.py --kerberos on|off|auto` proves it at runtime without a KDC:
it enumerates winpr's SSPI packages (must list `Kerberos`) and calls
`AcquireCredentialsHandle("Kerberos")` with no identity. A live krb5 backend
goes into libkrb5 and returns e.g. `SEC_E_NO_CREDENTIALS` instantly; a build
without krb5 returns `SEC_E_UNSUPPORTED_FUNCTION`. Configuration at runtime is
the standard `/etc/krb5.conf` / `KRB5_CONFIG`; a ticket cache from `kinit` (or
`/u:user@REALM /p:...`) is used by the client as usual.

## Targeting older Windows (experimental)

FreeRDP 3.31 declares no Windows version floor of its own — the blockers are
in the toolchain. `--win-target {10,8.1,7}` (workflow input `win_target`)
switches them:

Legacy targets always build **DLLs** (`BUILD_SHARED_LIBS=ON`); what changes
is where the C runtime comes from (`--win-crt`, workflow input `win_crt`):

| | default `10` | `7`/`8.1` + `--win-crt static` (default) | `7`/`8.1` + `--win-crt dynamic` |
|---|---|---|---|
| `CMAKE_SYSTEM_VERSION` | host's | `6.1` / `6.3` | `6.1` / `6.3` |
| `_WIN32_WINNT` | `0x0A00` | `0x0601` / `0x0603` | `0x0601` / `0x0603` |
| CRT | dynamic | **static, linked in** | dynamic |
| Output | DLLs | DLLs | DLLs |
| Needs redistributable | yes (already present) | **no** | yes — and `--win-toolset v142` |
| Dependencies | `<arch>-windows` | **`<arch>-windows-static`** | `<arch>-windows` (v142-built) |
| Tested | yes | no | no |

**Why static is the default for legacy targets.** VS 2022's redistributable
dropped Windows 7/8.1 at v14.40, so a DLL importing `vcruntime140.dll` cannot
load there. Linking the CRT statically removes that dependency entirely and
works with the toolchain GitHub runners already have.

FreeRDP normally forbids this combination (`cmake/MSVCRuntime.cmake`: "Static
CRT is only supported in a fully static build"). The build patches that guard
down to a warning, because the rule exists to prevent *mixing* runtimes — it
is safe when every component uses the same static CRT, which is what the
`-windows-static` vcpkg triplet arranges. Get that wrong and the symptom is
random crashes when memory is freed across a DLL boundary, not a link error,
so build the dependencies with `build_deps.py --win-crt static` (the workflow
does this automatically).

The `dynamic` route is the alternative: keep `vcruntime140.dll` but build
with `--win-toolset v142` (VS 2019), whose redistributable still supports
those systems. It needs those build tools installed — GitHub's `windows-2022`
image ships v143 only.

Two things this does **not** solve, so treat the result as an experiment:
vcpkg's OpenSSL/zlib in the deps prefix are built for modern Windows and
would need rebuilding with a matching toolset (VS 2019 / v142 or older), and
nothing — upstream or here — tests these systems; there is no CI runner for
them. arm64 rejects the option, since Windows on ARM starts at Windows 10.

## Viewing logs

FreeRDP logs through WinPR's WLog. On Linux/macOS every executable prints to
the terminal. On Windows `wfreerdp.exe` is built with `WITH_WIN_CONSOLE=ON`
(console subsystem) so its output appears in the cmd/PowerShell window too;
`/log-level:DEBUG` raises verbosity, `/log-filters:com.freerdp.core:TRACE`
targets modules. To capture to a file on any platform:

```
WLOG_APPENDER=FILE  WLOG_FILEAPPENDER_OUTPUT_FILE_PATH=<dir>
WLOG_FILEAPPENDER_OUTPUT_FILE_NAME=freerdp.log  WLOG_LEVEL=INFO
```

(set as environment variables before launching).

## Validation

`validate_build.py` is the executable definition of "works":

* `libs` — each core library loads by absolute path in a fresh interpreter with
  library paths scrubbed.
* `channels.*` — server contexts exported; every client channel resolves through FreeRDP's own `freerdp_channels_load_static_addin_entry()` (strip-proof).
* `kerberos` — SSPI package list + live-backend probe (see the Kerberos section).
* `media.linked / media.h264 / media.dsp` — libfreerdp3 imports FFmpeg and
  OpenH264 and they are staged; `h264_context_new()` returns a context for both
  decoder and encoder; `freerdp_dsp_supports_format()` accepts AAC and Opus.
* `ffmpeg.*` — test pattern → `libopenh264` → Annex-B → ffprobe counts 25
  frames; sine → AAC → PCM.
* `openh264.*` — `WelsGetCodecVersion`; `h264dec` decodes to the exact byte count.
* `libusb.*` — `libusb_init` / `libusb_get_device_list` (0 devices is fine on CI).
* `executables` — all dynamic deps resolve; each answers `/version` etc.;
  `winpr-makecert` produces a certificate.
* `loopback` (Linux) — `sfreerdp-server` + `xfreerdp` under Xvfb: TLS session
  activates, RDPSND is negotiated, dynamic channels open.

## When a CI leg fails

Every build job uploads a `diagnostics-<platform>-<profile>` artifact on
failure containing `CMakeCache.txt`, `CMakeConfigureLog.yaml` /
`CMakeError.log` and the resolved `vcpkg.json` (Windows). The real cause of a
CMake configure failure is almost always in those files rather than in the
console log; attach them when reporting a problem.

Every job also starts with a version handshake (`--require-version N`) so a
stale `scripts/` directory fails immediately with an explanation.

## Releases

Artifacts (30-day retention) are listed with direct links in each run's
Summary. Additionally the `links` job attaches every artifact to the rolling
pre-release `freerdp-libs-<freerdp_ref>` on each push to `main`, on
`workflow_dispatch` with `publish_release`, and on `release: published`, so
there are permanent download URLs of the form
`https://github.com/<owner>/<repo>/releases/download/freerdp-libs-3.35.0/freerdp-3.35.0-<platform>-<profile>.tar.gz`
(`.zip` on Windows).

## Reproducibility

Sources are pinned by version and SHA-256 (`KNOWN_HASHES`); `vcpkg.json` pins
a registry baseline (resolved at build time against the runner's vcpkg clone,
falling back to its HEAD if the pinned commit is absent - the chosen commit is
printed and stored in the diagnostics); FreeRDP is pinned by tag (`--ref`, default 3.35.0). CI
caches `build/deps/<label>` keyed on the hash of `build_deps.py` +
`vcpkg.json`, so a dependency change rebuilds everything and nothing else does.
To bump a dependency: change the version in `SOURCES`, run
`build_deps.py --print-hashes`, paste the hashes, commit.

## Known limits

* Windows `arm64` and `x86` FreeRDP builds are cross-compiled; the workflow
  load-tests arm64 natively on `windows-11-arm` and x86 with a 32-bit Python.
* GSM 6.10, MS-ADPCM, G.723.1 and A-law/µ-law audio go through FreeRDP's
  built-in codecs, not FFmpeg (upstream filters them out of the FFmpeg backend
  unless `WITH_DSP_EXPERIMENTAL`).
* The Linux path of all three scripts has been exercised end to end; the
  macOS, Windows, Android and iOS paths are written against upstream build
  documentation and FreeRDP's CMake and are verified by the workflow's own
  per-platform validation steps.
