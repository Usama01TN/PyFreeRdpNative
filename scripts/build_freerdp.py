#!/usr/bin/env python3
"""
build_freerdp.py - fetch + compile FreeRDP (client + server), copy artifacts
                   into pyfreerdpnative/_libs/.

Usage:
    python scripts/build_freerdp.py [--ref 3.35.1]
                                    [--prefix /opt/freerdp]
                                    [--target {host,android,ios}]
                                    [--abi arm64-v8a]
                                    [--jobs 8]
                                    [--profile {full,client-only,server-only,minimal}]
                                    [--enable-channel NAME ...]
                                    [--disable-channel NAME ...]
                                    [--no-channels] [--list-channels]

Profiles
--------
    full          (default) Build client + server + shadow server + proxy.
                  Produces libfreerdp-client3, libfreerdp-server3,
                  libfreerdp-shadow3, plus winpr3, freerdp3.
    client-only   Skip server-side libs. Smaller, faster build.
    server-only   Skip client-side display/input glue.
    minimal       Library cores only - no sample binaries, no manpages,
                  no proxy, no shadow. Useful for embedded mobile builds
                  where you only want libfreerdp + libfreerdp-server.

Why --profile=full is the default
---------------------------------
The previous version of this script built client-only. That kept the build
modest but meant `freerdp-server3.so` never landed in `_libs/`, so the
Python server bindings (server.py, peer.py) had nothing to link against at
runtime. Anyone using RdpServer would get FreeRdpNotFoundError. We now build
both halves by default so the Python package is functional out of the box.

Channels (virtual channels: clipboard, audio, drive redirection, gfx, ...)
--------------------------------------------------------------------------
FreeRDP ships ~30 channels under channels/. Each has a client half and/or a
server half, selected with three CMake switches per channel:

    CHANNEL_<NAME>          master switch
    CHANNEL_<NAME>_CLIENT   compile the client side into libfreerdp-client3
    CHANNEL_<NAME>_SERVER   compile the server side into libfreerdp-server3

In FreeRDP 3.x channels are NOT separate plugin .so files: they are OBJECT
libraries linked into the client/server library and registered through a
generated static entry table. So there is nothing extra to copy into
_libs/ and no plugin path to configure at runtime - but it also means the
decision of which channels exist is made at *configure* time, and a
silently-disabled channel simply isn't there. This script therefore:

    * passes every CHANNEL_* switch explicitly (see CHANNELS below) instead
      of trusting upstream defaults, which vary by platform;
    * enables the server side of every channel that has one whenever the
      profile builds the server, so RdpServer can negotiate
      clipboard/audio/gfx/rail/etc. with connecting clients;
    * enables the client side of every channel whose dependencies are met
      by the default toolchain, and leaves the ones that need extra system
      libraries to the platform and dependency probes below;
    * re-reads CMakeCache.txt after configure and fails fast if CMake
      dropped a channel we asked for.

CLI:
    --enable-channel NAME     turn on a default-off channel (repeatable)
    --disable-channel NAME    turn off a default-on channel (repeatable)
    --no-channels             WITH_CHANNELS=OFF - bare protocol build
    --list-channels           print the table below and exit

Style: Py2-compatible syntax. Runs on Python 3.
"""
import argparse
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile

REPO_URL = "https://github.com/FreeRDP/FreeRDP.git"
DEFAULT_REF = "3.35.1"  # old versions: "3.33.0", "3.32.2", "3.16.0"


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def run(cmd, cwd=None, env=None, check=True):
    printable = " ".join(str(c) for c in cmd)
    print("\n$ {0}".format(printable))
    sys.stdout.flush()
    proc = subprocess.run(cmd, cwd=cwd, env=env)
    if check and proc.returncode != 0:
        save_diagnostics(cmd)
        raise SystemExit("Command failed (exit {0}): {1}".format(
            proc.returncode, printable))
    return proc.returncode


def save_diagnostics(cmd=None):
    """
    Copy CMake's configure/build logs into <repo>/build/diagnostics so CI can
    upload them when a step fails (the interesting error is often in
    CMakeConfigureLog.yaml, not in the console output).
    """
    build_dir = None
    if cmd:
        for i, c in enumerate(cmd):
            if c == "-B" and i + 1 < len(cmd):
                build_dir = cmd[i + 1]
            elif c == "--build" and i + 1 < len(cmd):
                build_dir = cmd[i + 1]
            elif c == "--install" and i + 1 < len(cmd):
                build_dir = cmd[i + 1]
    build_dir = build_dir or os.environ.get("PYFREERDP_BUILD_DIR")
    if not build_dir or not os.path.isdir(build_dir):
        return
    out = os.path.join(repo_root(), "build", "diagnostics")
    if not os.path.isdir(out):
        os.makedirs(out)
    for rel in ("CMakeCache.txt", os.path.join("CMakeFiles", "CMakeConfigureLog.yaml"),
                os.path.join("CMakeFiles", "CMakeOutput.log"),
                os.path.join("CMakeFiles", "CMakeError.log"), ".ninja_log"):
        p = os.path.join(build_dir, rel)
        if os.path.isfile(p):
            shutil.copy2(p, os.path.join(out, os.path.basename(p)))
    print("[diagnostics] CMake logs copied to {0}".format(out))


def usable_ninja():
    """
    Ninja, when it is new enough: Qt's AUTOMOC (the Qt AAD helper, FreeRDP 3.33)
    writes rules with several outputs and a depfile, which Ninja < 1.10 rejects
    ("multiple outputs aren't (yet?) supported by depslog") - AlmaLinux 8
    (manylinux_2_28) ships 1.8.2. Older Ninja -> CMake's default generator.
    """
    ninja = tool_path("ninja")
    if not ninja:
        return False
    try:
        out = subprocess.check_output([ninja, "--version"], stderr=subprocess.STDOUT).decode().strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    version = tuple(int(p) for p in re.findall(r"\d+", out)[:2])
    if version >= (1, 10):
        return True
    print("[build] ninja {0} is too old (needs 1.10+ for Qt's AUTOMOC): using "
          "CMake's default generator instead".format(out))
    return False


def have(tool):
    return shutil.which(tool) is not None


def tool_path(tool):
    """
    The file to run for a tool: shutil.which's answer. On Windows which() also
    finds .bat/.cmd files (PATHEXT, e.g. Strawberry Perl's pkg-config.bat),
    but CreateProcess only adds .exe to a bare name - running "pkg-config"
    then fails with FileNotFoundError although have() said yes. Running the
    resolved path works everywhere.
    """
    return shutil.which(tool)


def require_tools(tools):
    missing = [t for t in tools if not have(t)]
    if missing:
        raise SystemExit(
            "Missing required tools: {0}. Install them and retry.".format(
                missing))


def package_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def repo_root():
    # The script lives in <repo>/scripts/, so the repo is package_root().
    # (Used for build/<target> install dirs, cmake/toolchains/, build/deps/.)
    return package_root()


# ---------------------------------------------------------------------------
# Source acquisition
# ---------------------------------------------------------------------------

def fetch_source(ref, dest):
    src = os.path.join(dest, "FreeRDP")
    if os.path.isdir(os.path.join(src, ".git")):
        print("[fetch] Reusing existing checkout at {0}".format(src))
        run(["git", "fetch", "--tags", "--depth=1", "origin", ref], cwd=src)
        run(["git", "checkout", "--force", ref], cwd=src)
        return src
    if not os.path.isdir(dest):
        os.makedirs(dest)
    run(["git", "clone", "--depth=1", "--branch", ref, REPO_URL, src])
    return src


# ---------------------------------------------------------------------------
# CMake option assembly
# ---------------------------------------------------------------------------

# Channel table, taken from channels/*/ChannelOptions.cmake in FreeRDP
# 3.35.1. Keys are the CMake channel names (CHANNEL_<NAME> after upper()).
#
#   type    : "static" (goes over the MCS/static virtual channel layer),
#             "dynamic" (needs drdynvc), "device" (needs rdpdr).
#   client  : upstream ships a client implementation
#   server  : upstream ships a server implementation
#   default : should this script build it when nothing is said? Differs
#             from upstream where the channel needs extra -dev packages or
#             is deprecated/experimental (see 'deps' / 'note').
#   deps    : extra system libraries the *client* side pulls in
#   extra   : additional -D flags to pass when the channel is enabled
CHANNELS = {
    # -- transports (everything else rides on these) ----------------------
    "drdynvc":  dict(type="static",  client=True,  server=True,  default=True,
                     note="dynamic virtual channel transport (required by "
                          "every 'dynamic' channel)"),
    "rdpdr":    dict(type="static",  client=True,  server=True,  default=True,
                     note="device redirection transport (required by every "
                          "'device' channel)"),
    # -- core desktop features --------------------------------------------
    "cliprdr":  dict(type="static",  client=True,  server=True,  default=True,
                     note="clipboard"),
    "rdpsnd":   dict(type="static",  client=True,  server=True,  default=True,
                     note="audio output"),
    "audin":    dict(type="dynamic", client=True,  server=True,  default=True,
                     note="audio input / microphone"),
    "rdpgfx":   dict(type="dynamic", client=True,  server=True,  default=True,
                     note="graphics pipeline (RDPEGFX)"),
    "disp":     dict(type="dynamic", client=True,  server=True,  default=True,
                     note="display control: resize, multimon"),
    "rail":     dict(type="static",  client=True,  server=True,  default=True,
                     note="RemoteApp"),
    "rdpei":    dict(type="dynamic", client=True,  server=True,  default=True,
                     note="multitouch input"),
    "ainput":   dict(type="dynamic", client=True,  server=True,  default=True,
                     note="advanced (relative) mouse input"),
    "location": dict(type="dynamic", client=True,  server=True,  default=True,
                     note="geolocation redirection"),
    "echo":     dict(type="dynamic", client=True,  server=True,  default=True,
                     note="echo channel, latency probing"),
    "encomsp":  dict(type="static",  client=True,  server=True,  default=True,
                     note="multiparty / shadowing control"),
    "remdesk":  dict(type="static",  client=True,  server=True,  default=True,
                     note="remote assistance"),
    "drive":    dict(type="device",  client=True,  server=False, default=True,
                     note="drive redirection (client only)"),
    "smartcard": dict(type="device", client=True,  server=False, default=True,
                     note="smartcard redirection; pcsc-lite is dlopen'ed at "
                          "runtime, no build-time dep"),
    "video":    dict(type="dynamic", client=True,  server=False, default=True,
                     note="video optimized remoting (client only)"),
    "geometry": dict(type="dynamic", client=True,  server=False, default=True,
                     note="geometry tracking, used by video (client only)"),
    "serial":   dict(type="device",  client=True,  server=False, default=True,
                     note="serial port redirection; Linux only",
                     platforms=("Linux",)),
    "parallel": dict(type="device",  client=True,  server=False, default=True,
                     note="parallel port redirection; Linux only",
                     platforms=("Linux",)),
    "rdpeci":   dict(type="dynamic", client=True,  server=False, default=True,
                     note="Core Input (keyboard and mouse)"),
    "rdaccess": dict(type="dynamic", client=True,  server=False, default=True,
                     platforms=("Linux", "Darwin", "Android", "iOS"),
                     note="NVDA speech and braille relay over Unix sockets"),
    "rdpemsc":  dict(type="dynamic", client=True,  server=True, default=True,
                     note="mouse cursor shape"),
    # -- server-only channels (no client half exists upstream) ------------
    "telemetry": dict(type="dynamic", client=False, server=True, default=True,
                      note="telemetry (server only)"),
    "gfxredir": dict(type="dynamic", client=False, server=True,  default=False,
                     note="graphics redirection, upstream default OFF "
                          "(server only)"),
    # -- channels with a platform-specific backend or extra dependencies --
    "rdpecam":  dict(type="dynamic", client=True,  server=True,  default=True,
                     note="camera: V4L, AVFoundation, Android Camera2, "
                          "FFmpeg movie or GStreamer; server needs no capture API",
                     deps="camera", client_default=False),
    "urbdrc":   dict(type="dynamic", client=True,  server=False, default=False,
                     note="USB redirection; needs libusb-1.0",
                     deps="libusb"),
    "printer":  dict(type="device",  client=True,  server=False, default=True,
                     platforms=("Linux", "Darwin", "Windows"),
                     note="CUPS on Linux/macOS, native spooler on Windows",
                     deps="cups"),
    "tsmf":     dict(type="dynamic", client=True,  server=False, default=False,
                     note="legacy multimedia redirection; deprecated, needs "
                          "GStreamer or FFmpeg", deps="gstreamer"),
    # -- upstream default OFF, niche -------------------------------------
    "rdpear":   dict(type="dynamic", client=True,  server=False, default=False,
                     note="Kerberos/NTLM remote credential guard; optional "
                          "krb5 dep, upstream default OFF"),
    "rdp2tcp":  dict(type="static",  client=True,  server=False, default=True,
                     note="TCP tunnelling over a static channel, upstream "
                          "default OFF"),
    "sshagent": dict(type="dynamic", client=True,  server=False, default=False,
                     note="ssh-agent forwarding, unavailable on Windows"),
}

# Bumped whenever the CLI/behaviour changes in a way the workflows depend on.
# .github/workflows/*.yml run `--require-version N` first so a stale copy of
# this script fails in one second with a clear message instead of ten minutes
# into a CMake configure with baffling errors.
BUILD_SCRIPT_VERSION = 48

# ---------------------------------------------------------------------------
# Build profiles
# ---------------------------------------------------------------------------
#
#   minimal      size-optimised library package: libwinpr3, libfreerdp3,
#                libfreerdp-client3, libfreerdp-server3 with platform channels.
#                MinSizeRel, stripped, no executables or shadow/proxy.
#                The selected edition controls the media libraries.
#
#   full         feature-complete: everything minimal has, plus FFmpeg +
#                OpenH264 (H.264 encode/decode, AAC/Opus DSP, swscale),
#                libusb (urbdrc USB redirection; rdpecam camera on Linux),
#                the proxy and sample servers, winpr tools, the platform
#                client(s), and - where upstream supports it - the shadow
#                server. Release build. Executables are staged in _libs/.
#
#   client-only / server-only   library-only variants of minimal.
#
# What "full" can include differs per platform; the table below is the
# single source of truth (facts from FreeRDP's own CMake):
#
#   shadow     server/CMakeLists.txt: "Mac shadow server implementation no
#              longer compiles". Linux and Windows provide shadow backends.
#   proxy      portable (needs cJSON for config) -> desktop hosts.
#   sample     portable -> desktop hosts (it is the loopback test server).
#   client     xfreerdp/wlfreerdp (Linux, X11/Wayland), wfreerdp (Windows),
#              sdl-freerdp (any desktop with SDL3 + SDL3_ttf; probed).
#   mobile     Android/iOS get libraries only: no executables can run there,
#              proxy/shadow make no sense; media + channels are included.

FULL_PLATFORM = {
    #            shadow proxy  sample tools
    "Linux":    (True,  True,  True,  True),
    "Darwin":   (False, True,  True,  True),   # macOS shadow "no longer compiles"
    "Windows":  (True,  True,  True,  True),    # DXGI capture; upstream marks it
                                                # unmaintained - disable with
                                                # --no-windows-shadow if it breaks
    "Android":  (False, False, False, False),
    "iOS":      (False, False, False, False),
}


def profile_options(profile, host_os, sdl=False, windows_shadow=None,
                    webview=None):
    """-D switches that distinguish minimal from full (beyond channels)."""
    shadow, proxy, sample, tools = FULL_PLATFORM.get(
        host_os, (False, False, False, False))
    # Windows shadow (DXGI capture) is on by default (FULL_PLATFORM) but
    # upstream marks it unmaintained; windows_shadow=False force-disables it.
    # macOS can never build it ("no longer compiles").
    if host_os == "Windows" and windows_shadow is False:
        shadow = False
    want_client, want_server = PROFILE_SIDES[profile]
    if profile == "full":
        opts = [
            "-DCMAKE_BUILD_TYPE=Release",
            "-DWITH_SHADOW={0}".format("ON" if shadow and want_server else "OFF"),
            "-DWITH_PROXY={0}".format("ON" if proxy and want_server else "OFF"),
            "-DWITH_PROXY_MODULES={0}".format(
                "ON" if proxy and want_server else "OFF"),
            "-DWITH_SAMPLE={0}".format("ON" if sample and want_server else "OFF"),
            "-DWITH_WINPR_TOOLS={0}".format("ON" if tools else "OFF"),
            "-DWITH_VERBOSE_WINPR_ASSERT=OFF",
        ]
        if want_client and host_os == "Windows":
            # wfreerdp.exe links wfreerdp-client3.dll (add_library follows
            # BUILD_SHARED_LIBS), but client/Windows/CMakeLists.txt only
            # installs that DLL when WITH_CLIENT_INTERFACE is ON. Without it
            # the executable ships without its own library
            # (STATUS_DLL_NOT_FOUND: wfreerdp-client3.dll).
            opts += ["-DWITH_CLIENT_WINDOWS=ON", "-DWITH_CLIENT_INTERFACE=ON",
                     # Console subsystem: WLog output (and /version) shows up
                     # in the cmd/PowerShell window like every other FreeRDP
                     # executable, instead of vanishing in a GUI-only process.
                     # Logs can still be redirected to a file with the
                     # WLOG_APPENDER=FILE environment variables.
                     "-DWITH_WIN_CONSOLE=ON"]
        if want_client and host_os in ("Linux", "Darwin", "Windows"):
            opts.append("-DWITH_CLIENT_SDL={0}".format("ON" if sdl else "OFF"))
            # Client UDP multitransport (MS-RDPEUDP/-RDPEUDP2/-RDPEMT), new and
            # experimental in 3.33.0, needs OpenSSL - every desktop build has it.
            # Without it the client declines the server's UDP offer.
            opts += ["-DWITH_RDPEUDP=ON", "-DWITH_RDPEUDP_SERVER=ON"]
            if sdl == "sdl3":
                opts += ["-DWITH_SDL_LINK_SHARED=ON", "-DWITH_SDL_AUDIO=ON"]
            if host_os == "Linux" and all(_pkg_config_has(m) for m in (
                    "libsystemd", "libpipewire-0.3", "libei-1.0 >= 1.1")):
                opts.append("-DWITH_SHADOW_MUTTER=ON")
            # AV2 is experimental. An empty codec stub is not useful.
            if host_os in ("Linux", "Darwin"):
                if _pkg_config_has("avm"):
                    opts += ["-DWITH_GFX_AV2=ON", "-DWITH_AVM=ON"]
                elif _pkg_config_has("dav2d"):
                    opts += ["-DWITH_GFX_AV2=ON", "-DWITH_DAV2D=ON"]
        return opts
    # minimal / client-only / server-only: small.
    return [
        "-DCMAKE_BUILD_TYPE=MinSizeRel",
        "-DWITH_CLIENT_WINDOWS=OFF",
        "-DWITH_SHADOW=OFF", "-DWITH_PROXY=OFF", "-DWITH_PROXY_MODULES=OFF",
        "-DWITH_SAMPLE=OFF", "-DWITH_WINPR_TOOLS=OFF", "-DWITH_MANPAGES=OFF",
        "-DWITH_WEBVIEW_AAD_AUTH_HELPER=OFF", "-DWITH_QT_AAD_AUTH_HELPER=OFF",
        "-DWITH_VERBOSE_WINPR_ASSERT=OFF", "-DWITH_CLIENT_SDL=OFF",
        "-DBUILD_TESTING=OFF",
    ]


def expected_libs(profile, host_os, windows_shadow=None):
    """Library families that must exist after the build, per platform."""
    libs = list(EXPECTED_LIBS[profile])
    shadow = FULL_PLATFORM.get(host_os, (False,))[0]
    if host_os == "Windows" and windows_shadow is False:
        shadow = False
    if profile == "full" and not shadow:
        libs = [l for l in libs if l != "freerdp-shadow"]
    # uwac (Wayland client backend) is built with WITH_WAYLAND, i.e. the
    # full profile on Linux only.
    if profile == "full" and host_os == "Linux":
        libs.append("uwac")
    # WITH_SHADOW builds two libraries: the server core (freerdp-shadow) and
    # its capture backend (freerdp-shadow-subsystem). "freerdp-shadow" alone
    # substring-matches the subsystem too, so require it explicitly.
    if shadow and profile == "full":
        libs.append("freerdp-shadow-subsystem")
    return libs


# AAD (Entra ID) login helpers, FreeRDP 3.33.0: out-of-process programs that show
# the Microsoft login page and report the redirect back over a JSON-RPC pipe
# pair (client/common/aad-helper-protocol.md). They replace 3.32's in-process
# WITH_WEBVIEW, which no longer exists. Both need winpr's JSON support.
#   webview  WITH_WEBVIEW_AAD_AUTH_HELPER  freerdp-webview-aad-helper
#            the OS browser engine: WebKitGTK (Linux), WKWebView (macOS),
#            Edge WebView2 (Windows). The webview library is fetched at
#            configure time, so the build host needs network access.
#   qt       WITH_QT_AAD_AUTH_HELPER       freerdp-qt-aad-helper
#            Qt 6 (or 5.12+) WebEngineWidgets. Only the helper is shipped, not
#            Qt WebEngine (far beyond a wheel's size): at run time it uses the
#            system's Qt or the one of an installed PySide6 / PyQt6-WebEngine
#            (see pyfreerdpnative.aad).
AAD_HELPERS = ("webview", "qt")
AAD_HELPER_BINARIES = {"webview": "freerdp-webview-aad-helper",
                       "qt": "freerdp-qt-aad-helper"}
LINUX_WEBVIEW_PC = ("webkit2gtk-4.1", "webkit2gtk-4.0", "webkitgtk-6.0")
QT_WEBENGINE_CMAKE = "Qt6WebEngineWidgets"


def webview_available(host_os):
    """Can the webview AAD helper be built on this platform?"""
    if host_os == "Linux":
        return any(_pkg_config_has(pc) for pc in LINUX_WEBVIEW_PC)
    if host_os == "Darwin":
        return True          # WKWebView from the system WebKit framework
    if host_os == "Windows":
        return True          # Edge WebView2 (loader built into the webview lib)
    return False


def qt_webengine_prefix(explicit=None):
    """
    Where Qt 6 WebEngineWidgets is, for the Qt AAD helper: an install prefix
    (given to the Qt helper's directory only, as PYFREERDPNATIVE_QT_PREFIX -
    see aad_helper_options), "" when CMake finds it on its own (a system Qt),
    or None when there is none. Looked up in: the explicit --qt-prefix, then
    QT_ROOT_DIR (set by aqtinstall / install-qt-action) and Qt6_DIR, then the
    usual system and Homebrew locations.
    """
    def has(prefix):
        return bool(glob.glob(os.path.join(prefix, "lib*", "cmake", QT_WEBENGINE_CMAKE))
                    or glob.glob(os.path.join(prefix, "lib", "*", "cmake", QT_WEBENGINE_CMAKE)))
    for candidate in (explicit, os.environ.get("QT_ROOT_DIR")):
        if candidate and has(candidate):
            return candidate
    qt6_dir = os.environ.get("Qt6_DIR")  # <prefix>/lib/cmake/Qt6
    if qt6_dir:
        prefix = os.path.normpath(os.path.join(qt6_dir, "..", "..", ".."))
        if has(prefix):
            return prefix
    if platform.system() != "Windows":
        for prefix in ("/usr", "/usr/local", "/opt/homebrew", "/opt/homebrew/opt/qt"):
            if has(prefix):
                return ""
    return None


def qt_version(prefix=None):
    """
    The Qt 6 version CMake finds in prefix ("" = the system's): read from
    Qt6ConfigVersion.cmake. None when there is none.
    """
    roots = [prefix] if prefix else ["/usr", "/usr/local", "/opt/homebrew", "/opt/homebrew/opt/qt"]
    pattern = re.compile(r'set\(PACKAGE_VERSION "([0-9.]+)"\)')
    for root in roots:  # Qt6ConfigVersion.cmake includes Qt6ConfigVersionImpl.cmake, which has it
        for path in (glob.glob(os.path.join(root, "lib*", "cmake", "Qt6", "Qt6ConfigVersion*.cmake"))
                     + glob.glob(os.path.join(root, "lib", "*", "cmake", "Qt6", "Qt6ConfigVersion*.cmake"))):
            with open(path) as fh:
                m = pattern.search(fh.read())
            if m:
                return m.group(1)
    return None


def aad_helper_options(host_os, profile, json_enabled, webview=None, qt=None,
                       qt_prefix=None):
    """
    -D switches for the two AAD helpers (and WITH_AAD), with the reason for
    each decision. webview/qt: True forces, False disables, None = when the
    dependencies are found. Returns (options, decisions dict).
    """
    off = ["-DWITH_WEBVIEW_AAD_AUTH_HELPER=OFF", "-DWITH_QT_AAD_AUTH_HELPER=OFF"]
    if profile != "full" or host_os not in ("Linux", "Darwin", "Windows"):
        return off, {"webview": "no (desktop full profile only)", "qt": "no (desktop full profile only)"}
    if not json_enabled:
        return off + ["-DWITH_AAD=OFF"], {k: "no (needs winpr JSON / cJSON)" for k in AAD_HELPERS}
    decisions, opts, prefixes = {}, ["-DWITH_AAD=ON"], []
    want_wv = webview if webview is not None else webview_available(host_os)
    decisions["webview"] = "yes" if want_wv else "no (no WebKitGTK found)"
    opts.append("-DWITH_WEBVIEW_AAD_AUTH_HELPER={0}".format("ON" if want_wv else "OFF"))
    found = qt_webengine_prefix(qt_prefix)
    want_qt = qt if qt is not None else found is not None
    if want_qt and found:
        prefixes.append(found)
    decisions["qt"] = ("yes ({0})".format(found or "system Qt") if want_qt
                       else "no (no Qt 6 WebEngineWidgets found; --qt-prefix)")
    opts.append("-DWITH_QT_AAD_AUTH_HELPER={0}".format("ON" if want_qt else "OFF"))
    if prefixes:
        # The Qt location reaches ONLY the Qt helper's directory (patched in by
        # _patch_qt_helper_scope). Neither global choice works:
        # * CMAKE_PREFIX_PATH: a binary Qt carries its own copies of libraries
        #   FreeRDP also looks for (Qt/lib/libicu*.so.56); FindICU took Qt's ICU
        #   library with the system's ICU headers and libwinpr3 failed to load
        #   ("undefined symbol u_errorName_74").
        # * Qt6_DIR: Qt finds its *Tools packages (Qt6CoreTools ...) through the
        #   prefix path, not through Qt6_DIR - Qt 6 is then "not found" and
        #   FreeRDP falls back to a required Qt 5.
        opts.append("-DPYFREERDPNATIVE_QT_PREFIX={0}".format(prefixes[0].replace("\\", "/")))
        if host_os == "Linux":
            # A downloaded Qt's WebEngine libraries depend on desktop libraries (NSS, ALSA, X11
            # extensions...) a build container lacks; ld would refuse to link the helper against
            # them. They are only needed at run time, on the user's machine.
            opts.append("-DCMAKE_EXE_LINKER_FLAGS=-Wl,--allow-shlib-undefined")
    return opts, decisions


def stage_aad_helpers(prefixes, libs_dir, qt_prefix=None):
    """
    Copy the AAD helpers (installed to <prefix>/libexec) next to the libraries
    and point them at them ($ORIGIN / @executable_path; Windows resolves DLLs
    from the executable's directory). Deliberately AFTER every dependency
    walk and WITHOUT one: their browser engine (WebKitGTK, Qt WebEngine,
    WebView2, WKWebView) stays the system's - bundling it would add hundreds
    of MB. Writes aad_helpers.json describing what was staged.
    """
    sysname = platform.system()
    staged = {}
    for pfx in prefixes:
        for kind, name in AAD_HELPER_BINARIES.items():
            for libexec in ("libexec", "bin"):
                src = os.path.join(pfx, libexec, name + (".exe" if sysname == "Windows" else ""))
                if kind not in staged and os.path.isfile(src):
                    dst = os.path.join(libs_dir, os.path.basename(src))
                    shutil.copy2(src, dst)
                    if sysname == "Windows":  # a WebView2Loader.dll or similar next to it
                        for dll in glob.glob(os.path.join(pfx, libexec, "WebView2Loader*.dll")):
                            shutil.copy2(dll, libs_dir)
                    staged[kind] = dst
    if sysname == "Linux":
        pe = _ensure_patchelf() if staged else None
        for p in staged.values():
            subprocess.check_call([pe, "--set-rpath", "$ORIGIN", p])
    elif sysname == "Darwin":
        for p in staged.values():
            _macho_add_rpath(p, "@executable_path", replace_prefix="@executable_path")
    manifest = {kind: {"file": os.path.basename(p)} for kind, p in staged.items()}
    if "qt" in manifest:  # The oldest Qt it runs with: the one it was built against.
        manifest["qt"]["qt_version"] = qt_version(qt_webengine_prefix(qt_prefix))
    with open(os.path.join(libs_dir, "aad_helpers.json"), "w") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
    for kind, p in sorted(staged.items()):
        print("[aad] {0} helper: {1}".format(kind, p))
    for kind in AAD_HELPERS:
        if kind not in staged:
            print("[aad] {0} helper: not built (its reason is in the CMake output)".format(kind))
    return staged


def sdl_available(host_os, deps_prefix=None):
    """
    Which SDL the sdl-freerdp client can be built against: "sdl3", "sdl2" or
    False. FreeRDP 3.35.1 prefers SDL3 and keeps a deprecated SDL2 client as a
    fallback (client/SDL/CMakeLists.txt auto-detects both); distributions
    older than SDL3 - Ubuntu 24.04, for instance - only ship SDL2.
    """
    if host_os == "Windows":
        if not deps_prefix:
            return False
        def has(stem):
            return bool(glob.glob(os.path.join(deps_prefix, "lib", stem)))
        if has("SDL3*.lib") and has("SDL3_ttf*.lib"):
            return "sdl3"
        if has("SDL2*.lib") and has("SDL2_ttf*.lib"):
            return "sdl2"
        return False
    if _pkg_config_has("sdl3") and any(_pkg_config_has(pc) for pc in
                                       ("sdl3-ttf", "SDL3_ttf", "sdl3_ttf")):
        return "sdl3"
    if _pkg_config_has("sdl2") and _pkg_config_has("SDL2_ttf"):
        return "sdl2"
    return False


# ---------------------------------------------------------------------------
# Kerberos policy
# ---------------------------------------------------------------------------
#
# FreeRDP implements Kerberos through winpr's SSPI. Where it comes from:
#
#   Linux     MIT krb5 (or Heimdal) via WITH_KRB5. The dependency walk
#             stages its runtime libraries in both profiles.
#   Windows   the OS: winpr uses native SSPI (WITH_NATIVE_SSPI is forced ON
#             for WIN32), so Kerberos/Negotiate come from secur32.dll.
#             Nothing to build or ship.
#   macOS     Use Homebrew MIT krb5 when installed. Apple's shim is
#             rejected by FindKRB5. --with-krb5 requires the brew package.
#   Android   OFF - upstream CI sets WITH_KRB5=OFF; no supported krb5 build.
#   iOS       OFF - same.

KRB5_RUNTIME_LIBS = ("libkrb5.", "libk5crypto.", "libcom_err.",
                     "libkrb5support.", "libgssapi_krb5.")


def krb5_options(profile, host_os, target="host", with_krb5=None):
    """
    Return (-D switches, list of dirs holding the krb5 runtime libs to bundle
    or None). with_krb5 True/False overrides the policy; None applies it.
    """
    if target in ("android", "ios") or host_os in ("Android", "iOS"):
        if with_krb5:
            raise SystemExit("Kerberos (WITH_KRB5) is not supported on "
                             "Android/iOS builds of FreeRDP")
        return ["-DWITH_KRB5=OFF"], None
    if host_os == "Windows":
        # Native SSPI: Kerberos is provided by Windows itself.
        return [], None
    if host_os == "Darwin":
        if with_krb5 is False:
            return ["-DWITH_KRB5=OFF"], None
        cfg = None
        if have("brew"):
            try:
                pfx = subprocess.check_output(["brew", "--prefix", "krb5"],
                                              stderr=subprocess.DEVNULL
                                              ).decode().strip()
                if os.path.isfile(os.path.join(pfx, "bin", "krb5-config")):
                    cfg = os.path.join(pfx, "bin", "krb5-config")
            except (OSError, subprocess.CalledProcessError):
                pass
        if not cfg and with_krb5 is None:
            print("[probe] Homebrew MIT Kerberos unavailable; skipping krb5")
            return ["-DWITH_KRB5=OFF"], None
        if not cfg:
            raise SystemExit("--with-krb5 on macOS needs Homebrew MIT "
                             "Kerberos: brew install krb5")
        libdir = os.path.join(os.path.dirname(os.path.dirname(cfg)), "lib")
        return ["-DWITH_KRB5=ON", "-DKRB5_ROOT_CONFIG={0}".format(cfg)], [libdir]
    # Linux
    if with_krb5 is False:
        return ["-DWITH_KRB5=OFF"], None
    if not have("krb5-config"):
        if profile == "full" or with_krb5:
            raise SystemExit(
                "Kerberos is part of the full profile on Linux but "
                "krb5-config was not found. Install libkrb5-dev / krb5-devel, "
                "or pass --without-krb5.")
        print("\n[warn] krb5-config not found - minimal build without "
              "Kerberos (WITH_KRB5=OFF). NLA still works via NTLM.")
        return ["-DWITH_KRB5=OFF"], None
    libdirs = None
    if profile == "full":
        # Where the distro keeps the krb5 runtime libs (for bundling into
        # _libs): krb5-config's -L dir, its parent (Debian puts dev links in
        # mit-krb5/ but the .so.N runtime files one level up), and the usual
        # multiarch/lib64 dirs.
        libdirs = []
        try:
            out = subprocess.check_output(["krb5-config", "--libs"]).decode()
            for t in out.split():
                if t.startswith("-L"):
                    libdirs += [t[2:], os.path.dirname(t[2:])]
        except (OSError, subprocess.CalledProcessError):
            pass
        libdirs += ["/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu",
                    "/usr/lib64", "/lib64", "/usr/lib"]
        libdirs = [d for i, d in enumerate(libdirs)
                   if os.path.isdir(d) and d not in libdirs[:i]]
    return ["-DWITH_KRB5=ON"], libdirs


# Which flags a profile wants at all.
PROFILE_SIDES = {
    "full":        (True, True),
    "client-only": (True, False),
    "server-only": (False, True),
    "minimal":     (True, True),
}


def _norm_set(names):
    names = set(n.strip().lower() for n in (names or []) if n.strip())
    if "rdeci" in names:
        names.remove("rdeci")
        names.add("rdpeci")
    return names


def resolve_channels(profile, host_os, enable=None, disable=None):
    """
    Decide, for every channel, whether its client and server halves are
    built. Returns an ordered list of
        (name, channel_on, client_on, server_on)
    tuples. Unknown names given via enable/disable are appended with both
    halves set according to the profile so new upstream channels can be
    used without editing CHANNELS.
    """
    enable = _norm_set(enable)
    disable = _norm_set(disable)
    clash = enable & disable
    if clash:
        raise SystemExit(
            "Channels listed as both --enable-channel and "
            "--disable-channel: {0}".format(sorted(clash)))

    want_client, want_server = PROFILE_SIDES[profile]
    result = []
    for name, spec in CHANNELS.items():
        if name in disable:
            result.append((name, False, False, False))
            continue
        plats = spec.get("platforms")
        if name == "rdaccess" and host_os == "Windows" and name in enable:
            raise SystemExit("rdaccess requires Unix sockets and is unsupported on Windows")
        if name == "sshagent" and host_os == "Windows" and name in enable:
            raise SystemExit("SSH agent forwarding is unsupported on Windows")
        if plats and host_os not in plats and name not in enable:
            result.append((name, False, False, False))
            continue
        native_camera = name == "rdpecam" and host_os in ("Android", "Darwin", "iOS")
        forced = name in enable or native_camera
        on = spec["default"] or forced
        client = (want_client and spec["client"] and on
                  and (forced or spec.get("client_default", True)))
        server = (want_server and spec["server"] and on
                  and (forced or spec.get("server_default", True)))
        channel_on = client or server
        result.append((name, channel_on, client, server))

    known = set(CHANNELS)
    for name in sorted(enable - known):
        result.append((name, True, want_client, want_server))
    for name in sorted(disable - known):
        result.append((name, False, False, False))
    return result


def channel_options(profile, host_os, enable=None, disable=None,
                    channels_enabled=True):
    """
    Return the -D switches that select which FreeRDP channels get built.
    """
    want_client, want_server = PROFILE_SIDES[profile]
    if not channels_enabled:
        return ["-DWITH_CHANNELS=OFF",
                "-DWITH_CLIENT_CHANNELS=OFF",
                "-DWITH_SERVER_CHANNELS=OFF"]

    opts = [
        "-DWITH_CHANNELS=ON",
        "-DWITH_CLIENT_CHANNELS={0}".format("ON" if want_client else "OFF"),
        "-DWITH_SERVER_CHANNELS={0}".format("ON" if want_server else "OFF"),
    ]
    extra = []
    for name, on, client, server in resolve_channels(profile, host_os,
                                                     enable, disable):
        up = name.upper()
        opts.append("-DCHANNEL_{0}={1}".format(up, "ON" if on else "OFF"))
        if on:
            opts.append("-DCHANNEL_{0}_CLIENT={1}".format(
                up, "ON" if client else "OFF"))
            opts.append("-DCHANNEL_{0}_SERVER={1}".format(
                up, "ON" if server else "OFF"))
            if client:
                extra += CHANNELS.get(name, {}).get("extra", [])
    return opts + extra


def format_channel_table(profile, host_os, enable=None, disable=None):
    rows = resolve_channels(profile, host_os, enable, disable)
    lines = ["{0:<10} {1:<7} {2:<6} {3:<6}  {4}".format(
        "channel", "type", "client", "server", "notes")]
    for name, on, client, server in rows:
        spec = CHANNELS.get(name, {})
        lines.append("{0:<10} {1:<7} {2:<6} {3:<6}  {4}".format(
            name, spec.get("type", "?"),
            "ON" if client else ("-" if not spec.get("client", True) else "off"),
            "ON" if server else ("-" if not spec.get("server", True) else "off"),
            spec.get("note", "")))
    return "\n".join(lines)


def expected_channel_cache(profile, host_os, enable=None, disable=None):
    """CMakeCache keys -> expected 'ON'/'OFF', for post-configure checks."""
    expected = {}
    for name, on, client, server in resolve_channels(profile, host_os,
                                                     enable, disable):
        up = name.upper()
        expected["CHANNEL_{0}".format(up)] = "ON" if on else "OFF"
        if on:
            expected["CHANNEL_{0}_CLIENT".format(up)] = "ON" if client else "OFF"
            expected["CHANNEL_{0}_SERVER".format(up)] = "ON" if server else "OFF"
    return expected


def available_channel_options(src, opts):
    """Older --ref checkouts may lack a new client, but still ship its server."""
    for channel in ("rdaccess", "rdpeci", "rdpemsc"):
        root = os.path.join(src, "channels", channel)
        if os.path.isfile(os.path.join(root, "client", "CMakeLists.txt")):
            continue
        key = "-DCHANNEL_" + channel.upper()
        if key + "_CLIENT=ON" not in opts:
            continue
        print("[channels] {0} client unavailable in this checkout".format(channel))
        opts = [value for value in opts if value != key + "_CLIENT=ON"]
        if key + "_SERVER=ON" in opts:
            opts.append(key + "_CLIENT=OFF")
        else:
            opts = [value for value in opts if not value.startswith(key + "_")
                    and not value.startswith(key + "=")]
            opts.append(key + "=OFF")
    return opts


def verify_selected_channels(build_dir, opts, host_os, deps_prefix):
    """Verify the same plan sent to CMake, including the target's overrides."""
    if "-DWITH_CHANNELS=ON" not in opts:
        return
    expected = dict(value[2:].split("=", 1) for value in opts
                    if value.startswith("-DCHANNEL_") and "=" in value)
    verify_channel_cache(build_dir, expected)
    verify_client_table(build_dir, opts, host_os, deps_prefix)


def verify_client_table(build_dir, opts, host_os, deps_prefix):
    """A cached ON can survive a failed backend probe. Check the compiled-in table."""
    if "-DWITH_CLIENT_CHANNELS=ON" not in opts:
        return
    path = os.path.join(build_dir, "channels", "client", "tables.c")
    with open(path) as fh:
        table = fh.read()
    required = []
    for name in ("rdaccess", "rdpeci", "rdpemsc", "rdpecam"):
        if "-DCHANNEL_{0}_CLIENT=ON".format(name.upper()) in opts:
            required.append(name + "_DVCPluginEntry")
    if "-DCHANNEL_RDPECAM_CLIENT=ON" in opts:
        backends = [b for b in camera_backends(deps_prefix, host_os)
                    if b not in ("movie", "gst")]
        if "-DWITH_RDPECAM_MOVIE=ON" in opts:
            backends.append("movie")
        if "-DWITH_RDPECAM_GSTREAMER=ON" in opts:
            backends.append("gst")
        if not backends:
            raise SystemExit("[verify] no rdpecam backend selected")
        required.extend(b + "_freerdp_rdpecam_client_subsystem_entry" for b in backends)
    if "-DWITH_CUPS=ON" in opts:
        required.append("cups_freerdp_printer_client_subsystem_entry")
    for key, backend in (("WITH_OSS", "oss"), ("WITH_SDL_AUDIO", "sdl"),
                         ("WITH_IOSAUDIO", "ios")):
        if "-D{0}=ON".format(key) in opts:
            for name in ("rdpsnd", "audin"):
                if "-DCHANNEL_{0}_CLIENT=ON".format(name.upper()) in opts:
                    required.append("{0}_freerdp_{1}_client_subsystem_entry".format(backend, name))
    missing = [name for name in required if name not in table]
    if missing:
        raise SystemExit("[verify] missing static client entries: " + ", ".join(missing))
    print("[verify] static client entries: " + ", ".join(required))


def verify_channel_cache(build_dir, expected):
    """
    Read CMakeCache.txt after configure and make sure every CHANNEL_*
    switch we asked for actually stuck. cmake_dependent_option() will
    silently flip a channel OFF if its parent (drdynvc, rdpdr, WITH_SERVER
    ...) is off, and a missing dependency can do the same, so trusting the
    command line alone isn't enough.
    """
    cache = os.path.join(build_dir, "CMakeCache.txt")
    if not os.path.isfile(cache):
        print("[verify] no CMakeCache.txt at {0}; skipping channel "
              "check".format(cache))
        return
    actual = {}
    with open(cache) as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("CHANNEL_") or ":" not in line:
                continue
            key, _, rest = line.partition(":")
            _, _, val = rest.partition("=")
            actual[key] = val.strip().upper()

    problems = []
    for key, want in sorted(expected.items()):
        got = actual.get(key)
        if got is None:
            # Not in cache at all: unknown channel name or option not
            # declared in this FreeRDP version.
            if want == "ON":
                problems.append("{0}: not a known option in this FreeRDP "
                                "version".format(key))
            continue
        if (got in ("ON", "TRUE", "1")) != (want == "ON"):
            problems.append("{0}: wanted {1}, CMake resolved {2}".format(
                key, want, got))
    if problems:
        raise SystemExit(
            "\nChannel configuration mismatch after configure:\n  "
            + "\n  ".join(problems)
            + "\nCheck the configure output above for 'Could NOT find' "
              "lines, or drop the channel with --disable-channel.")
    on_client = sorted(k[len("CHANNEL_"):-len("_CLIENT")].lower()
                       for k, v in actual.items()
                       if k.endswith("_CLIENT") and v == "ON")
    on_server = sorted(k[len("CHANNEL_"):-len("_SERVER")].lower()
                       for k, v in actual.items()
                       if k.endswith("_SERVER") and v == "ON")
    print("[verify] client channels: {0}".format(
        ", ".join(on_client) or "none"))
    print("[verify] server channels: {0}".format(
        ", ".join(on_server) or "none"))


# CMake variables that are ;-separated lists: several sources (OpenSSL
# prefix, deps prefix) may each contribute, so merge rather than override.
_LIST_DEFINES = ("CMAKE_PREFIX_PATH", "CMAKE_FIND_ROOT_PATH",
                 "CMAKE_MODULE_PATH")
# Flag strings several sources may each add to: merged with spaces.
_FLAG_DEFINES = ("CMAKE_EXE_LINKER_FLAGS",)


def dedupe_defines(opts):
    """
    For -DKEY=VALUE entries keep only the last occurrence of each KEY (a
    channel's 'extra' flags may override something in the common list,
    e.g. WITH_CUPS). List-type variables (_LIST_DEFINES) are merged in
    order with ';' instead. Non -D entries are kept as is, in order.
    """
    def key_of(o):
        k = o[2:].split("=", 1)[0]
        return k.split(":", 1)[0]  # strip ":TYPE"

    merged = {}
    last = {}
    for i, o in enumerate(opts):
        if o.startswith("-D") and "=" in o:
            k = key_of(o)
            if k in _LIST_DEFINES or k in _FLAG_DEFINES:
                vals = merged.setdefault(k, [])
                for v in o.split("=", 1)[1].split(";" if k in _LIST_DEFINES else " "):
                    if v and v not in vals:
                        vals.append(v)
            last[k] = i
    out = []
    emitted = set()
    for i, o in enumerate(opts):
        if o.startswith("-D") and "=" in o:
            k = key_of(o)
            if k in _LIST_DEFINES or k in _FLAG_DEFINES:
                if k in emitted:
                    continue
                emitted.add(k)
                out.append("-D{0}={1}".format(k, (";" if k in _LIST_DEFINES else " ").join(merged[k])))
                continue
            if last[k] != i:
                continue
        out.append(o)
    return out


EDITIONS = ("standard", "ffmpeg", "openh264", "media", "media-gpl")


def deps_has_cjson(deps_prefix):
    """cJSON cross-built into the deps prefix (see build_deps.py)?"""
    if not deps_prefix:
        return False
    if deps_has(deps_prefix, "libcjson"):
        return True
    return bool(glob.glob(os.path.join(deps_prefix, "lib", "cmake", "cJSON*"))
                or glob.glob(os.path.join(deps_prefix, "lib", "*cjson*")))


def json_options(deps_prefix):
    """
    winpr needs a JSON library from FreeRDP 3.31 on. Its detection is not
    confined to the target sysroot, so a cross build otherwise finds the
    *host* json-c and then fails compiling winpr/utils/json/json-c.c
    ("json.h not found"). With a cJSON in the deps prefix we force cJSON
    only - WITH_CJSON_REQUIRED skips the json-c probe entirely and fails
    loudly if ours is not picked up, instead of silently falling back.
    """
    if deps_has_cjson(deps_prefix):
        return ["-DWITH_JSON_DISABLED=OFF", "-DWITH_CJSON_REQUIRED=ON",
                "-DWITH_JSONC_REQUIRED=OFF", "-DWITH_JANSSON_REQUIRED=OFF"]
    return ["-DWITH_JSON_DISABLED=ON"]


def deps_has_ffmpeg(deps_prefix):
    return bool(deps_prefix) and deps_has(deps_prefix, "libavcodec")


def deps_has_openh264(deps_prefix):
    return bool(deps_prefix) and deps_has(deps_prefix, "openh264")


def deps_media_available(deps_prefix):
    """Any media component present (FFmpeg and/or OpenH264)?"""
    return deps_has_ffmpeg(deps_prefix) or deps_has_openh264(deps_prefix)


def media_options(deps_prefix, host_os):
    """
    -D switches for whatever the build/deps/<label>-<edition> prefix (from
    scripts/build_deps.py) provides. FFmpeg and OpenH264 are switched
    independently so the ffmpeg / openh264 / media editions all work from
    the same code path:

      FFmpeg present   -> WITH_FFMPEG, WITH_DSP_FFMPEG (AAC/Opus), WITH_SWSCALE
                          (scaler) instead of cairo
      OpenH264 present -> WITH_OPENH264 (H.264 encode + decode)
      neither          -> only CMAKE_PREFIX_PATH (Windows: OpenSSL/zlib/cJSON)
    """
    if not deps_prefix:
        return []
    opts = ["-DCMAKE_PREFIX_PATH={0}".format(deps_prefix)]
    if deps_has_ffmpeg(deps_prefix):
        opts += ["-DWITH_FFMPEG=ON", "-DWITH_DSP_FFMPEG=ON",
                 "-DWITH_SWSCALE=ON", "-DWITH_CAIRO=OFF"]
    else:
        opts += ["-DWITH_FFMPEG=OFF", "-DWITH_DSP_FFMPEG=OFF",
                 "-DWITH_SWSCALE=OFF"]
    if deps_has_openh264(deps_prefix):
        opts += ["-DWITH_OPENH264=ON", "-DWITH_OPENH264_LOADING=OFF"]
        if host_os == "Windows":
            # vcpkg's openh264 port installs openh264.lib (not openh264_dll).
            opts.append("-DOPENH264_ROOT={0}".format(deps_prefix))
    else:
        opts.append("-DWITH_OPENH264=OFF")
    if deps_has(deps_prefix, "x264"):
        opts += ["-DWITH_VIDEO_FFMPEG=ON", "-DPYFREERDP_MEDIA_GPL=ON"]
    return opts


def deps_has(deps_prefix, pc_name):
    """True if <deps_prefix> carries a pkg-config file for pc_name."""
    if not deps_prefix:
        return False
    for sub in ("lib", "lib64"):
        if os.path.isfile(os.path.join(deps_prefix, sub, "pkgconfig",
                                       pc_name + ".pc")):
            return True
    # vcpkg flattens to lib/pkgconfig too, but check the .lib as fallback.
    stem = pc_name[3:] if pc_name.startswith("lib") else pc_name
    for sub in ("lib", "lib64"):
        for lib in (pc_name, stem, "lib" + stem):
            for ext in (".lib", ".a", ".so", ".dylib"):
                if os.path.isfile(os.path.join(deps_prefix, sub, lib + ext)):
                    return True
    return False


def camera_backends(deps_prefix, host_os):
    """Only probe libraries for the target. Never use the host SDK for mobile."""
    backends = []
    if host_os in ("Darwin", "iOS"):
        backends.append("avfoundation")
    elif host_os == "Android":
        backends.append("android")
    elif host_os == "Linux" and os.path.isfile("/usr/include/linux/videodev2.h"):
        # FreeRDP's V4L code talks to the kernel and links libusb for UVC.
        if deps_has(deps_prefix, "libusb-1.0") or _pkg_config_has("libusb-1.0"):
            backends.append("v4l")
    if all(deps_has(deps_prefix, pc) for pc in (
            "libavformat", "libavcodec", "libavutil", "libswscale")):
        backends.append("movie")
    # A GStreamer SDK can supply a real capture pipeline on Windows. Do
    # not pick up an unrelated desktop GStreamer on a cross build.
    if host_os in ("Linux", "Darwin", "Windows"):
        gst = ("gstreamer-1.0", "gstreamer-app-1.0", "gstreamer-video-1.0")
        if all(deps_has(deps_prefix, pc) for pc in gst) or (
                not backends and host_os == "Linux" and all(_pkg_config_has(pc) for pc in gst)):
            backends.append("gst")
    return backends


def media_channels(deps_prefix, host_os, target="host"):
    """Additional client channels provided by the target and its dependencies."""
    chans = []
    if deps_has(deps_prefix, "libusb-1.0") and host_os != "iOS" and target != "ios":
        chans.append("urbdrc")
    if camera_backends(deps_prefix, host_os):
        chans.append("rdpecam")
    return chans


def enabled_channels(profile, host_os, deps_prefix, enable=None, disable=None):
    """Explicit disables beat automatic selections, never an explicit enable."""
    names = _norm_set(enable)
    if PROFILE_SIDES[profile][0]:
        names.update(set(media_channels(deps_prefix, host_os)) - _norm_set(disable))
    return sorted(names)


def feature_options(host_os, deps_prefix, opts):
    """Derive dependent switches from the final client/channel choices."""
    def selected(name):
        return "-DCHANNEL_{0}_CLIENT=ON".format(name) in opts

    def switch(key, on):
        return "-D{0}={1}".format(key, "ON" if on else "OFF")

    unix = host_os in ("Linux", "Darwin")
    client = "-DWITH_CLIENT_COMMON=ON" in opts
    pcsc = unix and selected("SMARTCARD")
    uri = (host_os in ("Darwin", "Windows") or deps_has(deps_prefix, "liburiparser")
           or (host_os == "Linux" and _pkg_config_has("liburiparser")))
    extra = [switch("WITH_URIPARSER", uri), switch("WITH_PCSC", pcsc),
             switch("WITH_SMARTCARD_PCSC", pcsc), switch("WITH_PKCS11", pcsc)]
    if host_os != "Windows":
        extra.append(switch("WITH_CUPS", unix and selected("PRINTER")))
    elif client:
        extra.append(switch("WITH_CLIPRDR_FILE_WIN32", selected("CLIPRDR")))
    if host_os == "iOS":
        # FreeRDP 3.35.1 gates both native audio backends on this switch.
        extra.append(switch("WITH_IOSAUDIO", selected("AUDIN") or selected("RDPSND")))
    if host_os == "Linux" and client:
        sso = (deps_has(deps_prefix, "sso-mib") or _pkg_config_has("sso-mib >= 0.5.0"))
        extra += [switch("WITH_SSO_MIB", sso),
                  switch("WITH_OSS", os.path.isfile("/usr/include/linux/soundcard.h")
                         and (selected("AUDIN") or selected("RDPSND")))]
    if selected("RDPECAM"):
        backends = camera_backends(deps_prefix, host_os)
        if not backends:
            raise SystemExit("rdpecam client needs V4L + libusb, a GStreamer SDK "
                             "or an FFmpeg prefix with avformat/avcodec/avutil/swscale")
        extra += [switch("WITH_RDPECAM_MOVIE", "movie" in backends),
                  switch("WITH_RDPECAM_GSTREAMER", "gst" in backends)]
        if host_os == "Linux" and "v4l" not in backends:
            extra.append("-DCMAKE_DISABLE_FIND_PACKAGE_V4L=ON")
    return extra


def cmake_options_for(profile, host_os, enable_channels=None,
                      disable_channels=None, channels_enabled=True,
                      deps_prefix=None, executables=False, sdl=False,
                      windows_shadow=None, webview=None):
    """
    Return the list of -D CMake options for the given build profile.

    Flags here mirror upstream FreeRDP's documented switches (top-level
    CMakeLists.txt + cmake/ConfigOptions.cmake). We force-disable the
    heavy media stack (FFmpeg, OpenH264, GStreamer) by default to
    keep the build fast and reproducible; users who want H.264 server
    output can pass extra flags via PYFREERDP_EXTRA_CMAKE.
    """
    common = [
        "-DCMAKE_BUILD_TYPE=Release",
        "-DBUILD_SHARED_LIBS=ON",
        "-DWITH_MANPAGES=OFF",
        "-DWITH_SAMPLE=OFF",
        # OpenSSL is required by both halves for TLS / NLA / CredSSP.
        "-DWITH_OPENSSL=ON",
        # Heavy optional codecs off by default - see docstring.
        "-DWITH_FFMPEG=OFF",
        "-DWITH_DSP_FFMPEG=OFF",
        # WITH_SWSCALE defaults ON and does find_package(FFmpeg REQUIRED)
        # regardless of WITH_FFMPEG, which would abort configure. Use Cairo
        # for image scaling instead (host_dependency_probe() drops it if
        # cairo isn't installed - then there's no scaling at all).
        "-DWITH_SWSCALE=OFF",
        "-DWITH_CAIRO=ON",
        "-DWITH_OPENH264=OFF",
        "-DWITH_GSTREAMER_1_0=OFF",
        "-DWITH_PULSE=OFF",
        # cliprdr's file-transfer path on Linux wants FUSE3. Keep it off so
        # the clipboard channel builds without libfuse3-dev; text/image
        # clipboard still works. Re-enable via PYFREERDP_EXTRA_CMAKE.
        "-DWITH_FUSE=OFF",
    ]

    want_client, want_server = PROFILE_SIDES[profile]
    opts = [
        "-DWITH_CLIENT={0}".format("ON" if want_client else "OFF"),
        "-DWITH_CLIENT_COMMON={0}".format("ON" if want_client else "OFF"),
        "-DWITH_SERVER={0}".format("ON" if want_server else "OFF"),
    ]
    opts += profile_options(profile, host_os, sdl=sdl,
                            windows_shadow=windows_shadow, webview=webview)

    if host_os == "Linux":
        # X11/Wayland only matter for the xfreerdp/wlfreerdp executables;
        # the minimal library package skips them (and their -dev packages).
        gui = "ON" if profile == "full" else "OFF"
        # WITH_WAYLAND builds uwac ("Using Wayland As Client") and the
        # wlfreerdp client; uwac/CMakeLists.txt then treats Wayland as a
        # REQUIRED feature and hard-fails when it is absent. Older or
        # minimal distributions (CentOS 7 / manylinux2014) have no Wayland
        # at all, so detect it the way cairo and SDL are detected instead of
        # demanding it. Same for X11.
        wayland = gui
        if gui == "ON" and not (_pkg_config_has("wayland-client")
                                and _pkg_config_has("wayland-scanner")):
            print("\n[warn] wayland-client/wayland-scanner not found - building "
                  "with WITH_WAYLAND=OFF (no wlfreerdp). Install "
                  "libwayland-dev / wayland-devel + wayland-protocols to "
                  "enable it.")
            wayland = "OFF"
        x11 = gui
        if gui == "ON" and not _pkg_config_has("x11"):
            print("\n[warn] x11.pc not found - building with WITH_X11=OFF "
                  "(no xfreerdp). Install libx11-dev / libX11-devel to enable it.")
            x11 = "OFF"
        opts += [
            "-DWITH_X11={0}".format(x11),
            "-DWITH_WAYLAND={0}".format(wayland),
            "-DWITH_ALSA=ON",
        ]
    elif host_os == "Darwin":
        opts += [
            "-DWITH_X11=OFF", "-DWITH_WAYLAND=OFF", "-DWITH_ALSA=OFF",
            # NTLM needs MD4/RC4, which OpenSSL 3 only offers via its
            # "legacy" provider module - found through a path compiled into
            # the libcrypto we ship, i.e. not on the user's machine. winpr's
            # own implementations remove that runtime dependency.
            "-DWITH_INTERNAL_MD4=ON", "-DWITH_INTERNAL_MD5=ON",
            "-DWITH_INTERNAL_RC4=ON",
            # Upstream: "Mac platform server implementation no longer
            # compiles". The GUI clients aren't needed for a binding.
            "-DWITH_PLATFORM_SERVER=OFF",
            "-DWITH_CLIENT_MAC=OFF",   # Xcode/Cocoa app; sdl-freerdp instead
            # Relocatable dylibs: install names use @rpath so the files
            # can be moved into pyfreerdpnative/_libs and bundled by delocate.
            "-DCMAKE_INSTALL_NAME_DIR=@rpath",
            "-DCMAKE_OSX_DEPLOYMENT_TARGET=11.0",
        ]
    elif host_os == "Windows":
        opts += [
            "-DWITH_X11=OFF", "-DWITH_WAYLAND=OFF",
            "-DWITH_INTERNAL_MD4=ON", "-DWITH_INTERNAL_MD5=ON",   # see Darwin
            "-DWITH_INTERNAL_RC4=ON",
            # No cairo in the default vcpkg set (it is a very long build);
            # scaling is unavailable unless you add it via
            # PYFREERDP_EXTRA_CMAKE.
            "-DWITH_CAIRO=OFF",
            "-DWITH_PLATFORM_SERVER=OFF",
        ]
    # (WITH_CLIENT_WINDOWS / WITH_CLIENT_SDL are decided by profile_options.)

    if deps_prefix:
        opts += media_options(deps_prefix, host_os)
    if executables:
        opts += executable_options(profile, host_os)

    enabled = enabled_channels(profile, host_os, deps_prefix, enable_channels, disable_channels)
    opts += channel_options(profile, host_os, enabled, disable_channels, channels_enabled)
    opts += feature_options(host_os, deps_prefix, opts)
    return dedupe_defines(common + opts)


def executable_options(profile, host_os):
    """
    Turn on the executables that build cleanly on each platform:
      * winpr-makecert / winpr-hash   (WITH_WINPR_TOOLS, all platforms)
      * sfreerdp-server               (WITH_SAMPLE, all platforms)
      * xfreerdp / wlfreerdp          (Linux, via WITH_X11 / WITH_WAYLAND
                                       in the full profile)
      * wfreerdp                      (Windows)
      * freerdp-shadow-cli, freerdp-proxy (full profile only)
    """
    want_client, want_server = PROFILE_SIDES[profile]
    opts = ["-DWITH_WINPR_TOOLS=ON"]
    if want_server and host_os in ("Linux", "Darwin", "Windows"):
        opts.append("-DWITH_SAMPLE=ON")
    if want_client and host_os == "Windows":
        opts.append("-DWITH_CLIENT_WINDOWS=ON")
    return opts


# ---------------------------------------------------------------------------
# Host build (Linux / macOS / Windows native)
# ---------------------------------------------------------------------------

# Windows OS targets: CLI name -> (CMAKE_SYSTEM_VERSION, _WIN32_WINNT, note)
#
# "10" is the default and the only configuration upstream or we test. The
# older two exist because FreeRDP itself declares no Windows version floor -
# the blockers are all in the *toolchain*:
#
#   * the VC++ 2015-2022 redistributable dropped Windows 7/8.1 at v14.40
#     (VS 2022 17.10), so a DLL that imports vcruntime140.dll cannot load
#     there -> these targets force the STATIC CRT, which removes the
#     redistributable from the picture entirely;
#   * CMake otherwise targets the build host's Windows version, letting the
#     compiler bind Windows 10-only APIs.
#
# vcpkg's OpenSSL/zlib are built for modern Windows, so a 7/8.1 build also
# needs its dependencies rebuilt with the same toolset. Both are UNTESTED:
# no CI runner exists for those systems.
WINDOWS_OS_TARGETS = {
    "10":  ("10.0", "0x0A00", "Windows 10/11 (default, tested)"),
    "8.1": ("6.3", "0x0603", "Windows 8.1 (untested, static CRT)"),
    "7":   ("6.1", "0x0601", "Windows 7 SP1 (untested, static CRT)"),
}


def windows_os_options(win_target, arch="host", toolset=None, crt="auto"):
    """
    -D switches that make a Windows build target an older OS.

    crt:
      "dynamic"  DLLs + vcruntime140.dll. Needs --win-toolset v142/v141 for
                 Windows 7/8.1, because VS 2022's redistributable dropped
                 those systems at v14.40.
      "static"   DLLs with the CRT linked in: nothing to install on the
                 target and no version constraint from the runtime. Requires
                 all dependencies to be /MT too (vcpkg <arch>-windows-static)
                 and patches FreeRDP's guard against this combination.
      "auto"     dynamic when a toolset is given, otherwise static.
    """
    if not win_target or win_target == "10":
        return []
    sysver, winnt, note = WINDOWS_OS_TARGETS[win_target]
    if host_windows_arch(arch) == "arm64":
        raise SystemExit("--win-target {0} is meaningless for arm64: "
                         "Windows on ARM starts at Windows 10.".format(win_target))
    if crt == "auto":
        crt = "dynamic" if toolset else "static"
    opts = [
        "-DCMAKE_SYSTEM_VERSION={0}".format(sysver),
        "-DCMAKE_C_FLAGS=/D_WIN32_WINNT={0} /DWINVER={0}".format(winnt),
        "-DCMAKE_CXX_FLAGS=/D_WIN32_WINNT={0} /DWINVER={0}".format(winnt),
        # SDL3 and the sample/proxy servers are newer code that has not been
        # looked at for these systems; keep the build minimal.
        "-DWITH_CLIENT_SDL=OFF",
        "-DBUILD_SHARED_LIBS=ON",          # DLLs, always
    ]
    if crt == "static":
        opts.append(
            "-DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded$<$<CONFIG:Debug>:Debug>")
        print("\n[warn] --win-target {0}, static CRT: {1}.\n"
              "       Building DLLs that link the CRT statically - no "
              "vcruntime140.dll, nothing to install on the target.\n"
              "       EVERY dependency must use the same static CRT: build "
              "them with\n"
              "         scripts/build_deps.py --win-crt static\n"
              "       (vcpkg <arch>-windows-static). Mixing /MT and /MD gives "
              "cross-heap crashes, not link errors.\n"
              "       Untested by upstream and by this project."
              .format(win_target, note))
    else:
        print("\n[warn] --win-target {0}, dynamic CRT with toolset {1}: {2}.\n"
              "       The target needs that toolset's VC++ redistributable "
              "(and Windows 7 needs SP1 + KB4474419).\n"
              "       Untested by upstream and by this project."
              .format(win_target, toolset or "<none - VS 2022 will NOT run on "
                                            "Windows 7/8.1>", note))
    return opts


# Windows target architectures: CLI name -> (Visual Studio -A value,
# vcpkg triplet, PE machine type as reported by dumpbin / pefile).
WINDOWS_ARCHS = {
    "x64":   ("x64",   "x64-windows",   "x64"),
    "x86":   ("Win32", "x86-windows",   "x86"),
    "arm64": ("ARM64", "arm64-windows", "arm64"),
}


def host_windows_arch(arch="host"):
    """Normalise --arch for Windows builds; 'host' picks the runner's CPU."""
    if arch in (None, "", "host"):
        m = platform.machine().upper()
        if m == "ARM64":
            return "arm64"
        if m in ("X86", "I386", "I686"):
            return "x86"
        return "x64"
    if arch not in WINDOWS_ARCHS:
        raise SystemExit("Unknown --arch {0}; pick one of {1}".format(
            arch, sorted(WINDOWS_ARCHS)))
    return arch


def host_dependency_probe(host_os, arch="host", deps_prefix=None):
    """
    Look for optional-but-default-ON FreeRDP dependencies on the host and
    turn the matching feature off with a loud warning when they're absent,
    instead of letting CMake abort halfway through configure.

    Two things are handled this way, both of which find_package(REQUIRED)
    in 3.x and abort configure when absent:

      * Kerberos  (WITH_KRB5, default ON)        -> WITH_KRB5=OFF
      * ICU       (winpr unicode layer on Linux) -> WITH_UNICODE_BUILTIN=ON
      * Cairo     (image scaler we pick instead
                   of FFmpeg swscale)             -> WITH_CAIRO=OFF

    Everything else FreeRDP wants by default either ships with the
    toolchain or degrades gracefully with a CMake warning.
    """
    opts = []
    # (Kerberos is decided by krb5_options(), not probed here.)
    if host_os == "Darwin":
        if not os.environ.get("OPENSSL_ROOT_DIR") and have("brew"):
            # Homebrew's openssl@3 is keg-only, so CMake won't find it
            # without a hint.
            try:
                pfx = subprocess.check_output(
                    ["brew", "--prefix", "openssl@3"],
                    stderr=subprocess.DEVNULL).decode().strip()
            except (OSError, subprocess.CalledProcessError):
                pfx = ""
            if pfx and os.path.isdir(pfx):
                opts.append("-DOPENSSL_ROOT_DIR={0}".format(pfx))
    if host_os == "Windows":
        extra = os.environ.get("PYFREERDP_EXTRA_CMAKE", "")
        vcpkg = (os.environ.get("VCPKG_ROOT")
                 or os.environ.get("VCPKG_INSTALLATION_ROOT"))
        if vcpkg and "CMAKE_TOOLCHAIN_FILE" not in extra:
            tc = os.path.join(vcpkg, "scripts", "buildsystems", "vcpkg.cmake")
            if os.path.isfile(tc):
                triplet = os.environ.get(
                    "VCPKG_DEFAULT_TRIPLET",
                    WINDOWS_ARCHS[host_windows_arch(arch)][1])
                opts += ["-DCMAKE_TOOLCHAIN_FILE={0}".format(tc),
                         "-DVCPKG_TARGET_TRIPLET={0}".format(triplet)]
                print("[probe] using vcpkg toolchain {0} ({1})".format(
                    tc, triplet))
                # build_deps.py installs the manifest into
                # <deps>/vcpkg_installed; point the toolchain at it instead
                # of $VCPKG_ROOT/installed and keep it from re-running the
                # manifest against FreeRDP's own source tree.
                inst = os.path.join(deps_prefix or "", "vcpkg_installed")
                if deps_prefix and os.path.isdir(inst):
                    opts += ["-DVCPKG_INSTALLED_DIR={0}".format(inst),
                             "-DVCPKG_MANIFEST_MODE=OFF"]
    if host_os in ("Linux", "Darwin") and not _pkg_config_has("cairo"):
        print("\n[warn] cairo.pc not found - building with WITH_CAIRO=OFF. "
              "Screen scaling (SmartSizing) will be unavailable. Install "
              "libcairo2-dev / cairo-devel to enable it.")
        opts.append("-DWITH_CAIRO=OFF")
    if host_os == "Linux" and not _pkg_config_has("icu-uc"):
        print("\n[warn] ICU (icu-uc.pc) not found - building with "
              "WITH_UNICODE_BUILTIN=ON (winpr's own UTF-16 conversion). "
              "Install libicu-dev / libicu-devel to use system ICU.")
        opts.append("-DWITH_UNICODE_BUILTIN=ON")
    return opts


def _pkg_config_has(module):
    pkg_config = tool_path("pkg-config")
    if not pkg_config:
        return False
    try:
        return subprocess.run([pkg_config, "--exists", module],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    except OSError:  # found but not runnable: as good as absent
        return False


def deps_env(deps_prefix, cross=False):
    """Environment additions so pkg-config finds the deps prefix."""
    env = dict(os.environ)
    if cross:
        env.pop("PKG_CONFIG_PATH", None)
        env["PKG_CONFIG_LIBDIR"] = ""
    if not deps_prefix:
        return env
    pcs = [os.path.join(deps_prefix, "lib", "pkgconfig"),
           os.path.join(deps_prefix, "lib64", "pkgconfig")]
    key = "PKG_CONFIG_LIBDIR" if cross else "PKG_CONFIG_PATH"
    old = env.get(key)
    env[key] = os.pathsep.join(pcs + ([old] if old and not cross else []))
    if cross:
        env["PKG_CONFIG_SYSROOT_DIR"] = ""
    return env


def _patch_msvc_static_crt_guard(src):
    """
    cmake/MSVCRuntime.cmake refuses a static CRT whenever BUILD_SHARED_LIBS
    is on:

        if(IS_SHARED STREQUAL "-1")
          if(BUILD_SHARED_LIBS)
            message(FATAL_ERROR "Static CRT is only supported in a fully static build")

    That rule exists because mixing runtimes across a DLL boundary is
    dangerous - each CRT has its own heap, so memory allocated in one and
    freed in the other crashes. It is safe when *every* component uses the
    same static CRT, which is exactly what --win-crt static arranges (the
    dependencies come from a -windows-static vcpkg triplet). Downgrade the
    fatal error to a warning so DLLs can be built without a dependency on
    vcruntime140.dll - the only way to get loadable libraries for
    Windows 7/8.1 out of a current toolchain.
    """
    path = os.path.join(src, "cmake", "MSVCRuntime.cmake")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    guard = ('    if(BUILD_SHARED_LIBS)\n'
             '      message(FATAL_ERROR "Static CRT is only supported in a '
             'fully static build")\n'
             '    endif()')
    if guard not in text:
        if "pyfreerdpnative: static CRT in a shared build" in text:
            return                                   # already patched
        print("[patch] MSVCRuntime.cmake: guard not found, skipping "
              "(upstream may have changed it)")
        return
    replacement = (
        '    # pyfreerdpnative: static CRT in a shared build is allowed when every\n'
        '    # dependency uses the same static CRT (see --win-crt static).\n'
        '    if(BUILD_SHARED_LIBS)\n'
        '      message(WARNING "Static CRT with shared libraries: every "\n'
        '                      "dependency must also use /MT or you will get "\n'
        '                      "cross-heap allocation crashes")\n'
        '    endif()')
    text = text.replace(guard, replacement, 1)
    with open(path, "w") as fh:
        fh.write(text)
    print("[patch] cmake/MSVCRuntime.cmake: static CRT allowed in a shared "
          "build")


def _patch_ios_openh264_flags(src):
    """
    client/iOS/cmake/ExternalOpenH264.cmake builds OpenH264 with

        set(IOS_FLAGS "ENABLEPIC=Yes OS=ios ARCH=arm64 SDK_MIN=...")
        BUILD_COMMAND make ${IOS_FLAGS} ...

    A quoted CMake string is a single list element, so make receives the
    whole thing as ONE argument and OS=ios / ARCH=arm64 never take effect -
    OpenH264 is then built for the host instead of iOS. Turning the string
    into a real list (semicolons) passes them as separate arguments.
    """
    path = os.path.join(src, "client", "iOS", "cmake", "ExternalOpenH264.cmake")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    import re
    m = re.search(r'set\(IOS_FLAGS "([^"]+)"\)', text)
    if not m:
        return                      # already a list, or upstream changed it
    as_list = ";".join(m.group(1).split())
    text = text.replace(m.group(0), "set(IOS_FLAGS {0})".format(as_list), 1)
    with open(path, "w") as fh:
        fh.write(text)
    print("[patch] client/iOS ExternalOpenH264: IOS_FLAGS -> list ({0})".format(
        as_list))


# xiph retagged opus as v1.5.2; FreeRDP's super-build still points at the
# old un-prefixed tag, so the download 404s. URL + hash of the tag that
# actually exists:
OPUS_FIXED_TAG = "v1.5.2"
OPUS_FIXED_HASH = ("SHA256=9480e329e989f70d69886ded470c7f8cfe6c0667"
                   "cc4196d4837ac9e668fb7404")


def _patch_opus_download(src):
    """
    Make the iOS super-build's opus download verify.

    The URL and the pinned hash have disagreed in every release so far:

      * 3.31.1 fetched .../archive/refs/tags/${OPUS_VERSION}.tar.gz, but
        xiph's tag is v1.5.2, so the un-prefixed name 404s.
      * 3.32.2 fetches .../releases/download/v${OPUS_VERSION}/opus-...tar.gz
        and pins THAT tarball's hash - a consistent pair. The previous
        version of this patch rewrote only the hash (to the archive's),
        which broke the pair and made every download fail with
        "Hash mismatch, removing... Each download failed!".

    Rather than track which form this release ships, rewrite whatever opus
    URL is there to the v-tagged archive and pin the hash of exactly that
    tarball. Both are then guaranteed to agree.
    """
    import re
    ext = os.path.join(src, "client", "iOS", "cmake", "ExternalOpus.cmake")
    deps = os.path.join(src, "cmake", "DepVersions.cmake")
    if not os.path.isfile(ext):
        return
    wanted = "https://github.com/xiph/opus/archive/refs/tags/v${OPUS_VERSION}.tar.gz"
    with open(ext) as fh:
        text = fh.read()
    # any https URL that mentions opus, in whichever form this release uses
    new_text, n = re.subn(r"https://[^\s)]*?opus[^\s)]*?\.tar\.gz", wanted, text)
    if n and new_text != text:
        with open(ext, "w") as fh:
            fh.write(new_text)
        print("[patch] client/iOS ExternalOpus: opus URL -> v-tagged archive "
              "({0} occurrence{1})".format(n, "" if n == 1 else "s"))
    if not os.path.isfile(deps):
        return
    with open(deps) as fh:
        dtext = fh.read()
    m = re.search(r'set\(OPUS_HASH "([^"]+)"\)', dtext)
    if m and m.group(1) != OPUS_FIXED_HASH:
        dtext = dtext.replace(m.group(0),
                              'set(OPUS_HASH "{0}")'.format(OPUS_FIXED_HASH), 1)
        with open(deps, "w") as fh:
            fh.write(dtext)
        print("[patch] cmake/DepVersions: OPUS_HASH -> the v-tagged archive's")

def _patch_winpr_objc_bool(src):
    """
    winpr/wtypes.h picks BOOL to match Objective-C's when objc.h came first,
    but tests the wrong macro: defined(OBJC_BOOL_IS_BOOL) && OBJC_BOOL_IS_CHAR
    is false on arm64 (objc: bool, winpr: signed char) and true on x86-64
    (objc: signed char, winpr: bool) - the opposite every time. FreeRDP 3.33's
    webview AAD helper is the first non-ObjC code to include objc.h before
    winpr, and fails with "typedef redefinition with different types". Follow
    objc.h's own decision. Unchanged when objc.h is not included (no ABI change).
    """
    path = os.path.join(src, "winpr", "include", "winpr", "wtypes.h")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    old = "#if defined(OBJC_BOOL_IS_BOOL) && (OBJC_BOOL_IS_CHAR != 0)"
    if old not in text:
        return  # fixed upstream, or a different version
    with open(path, "w") as fh:
        fh.write(text.replace(old, "#if defined(OBJC_BOOL_IS_BOOL) && OBJC_BOOL_IS_BOOL "
                                   "/* pyfreerdpnative: follow objc.h */", 1))
    print("[patch] winpr/wtypes.h: BOOL follows objc.h's OBJC_BOOL_IS_BOOL")


def _patch_webview_helper_threads(src):
    """
    The webview AAD helper (FreeRDP 3.33) links only winpr and webview::core;
    libstdc++ needs pthread_create, which glibc < 2.34 keeps in a separate
    libpthread ("DSO missing from command line" on manylinux_2_28). Link the
    Threads package into that one target.
    """
    path = os.path.join(src, "client", "common", "webview-aad-helper", "CMakeLists.txt")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    old = "target_link_libraries(${PROJECT_NAME} PRIVATE winpr webview::core)"
    if "Threads::Threads" in text or old not in text:
        return
    with open(path, "w") as fh:
        fh.write(text.replace(old, "find_package(Threads REQUIRED) # pyfreerdpnative: libpthread on glibc < 2.34\n"
                                   "target_link_libraries(${PROJECT_NAME} PRIVATE winpr webview::core Threads::Threads)", 1))
    print("[patch] webview-aad-helper: links Threads::Threads")


def _patch_qt_helper_scope(src):
    """
    The Qt AAD helper (FreeRDP 3.33) looks for Qt with the build's global
    package search. Give it the Qt location (PYFREERDPNATIVE_QT_PREFIX) on
    CMAKE_PREFIX_PATH inside its own directory - CMake directory scope keeps it
    from every other find_package/find_library (see aad_helper_options). And
    the helper is optional: with no usable Qt it is skipped with a warning
    giving Qt's reason, instead of failing the build on a required Qt 5.
    """
    path = os.path.join(src, "client", "common", "qt-aad-helper", "CMakeLists.txt")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    if "PYFREERDPNATIVE_QT_PREFIX" in text:
        return
    lookup = "find_package(Qt6 QUIET COMPONENTS Widgets WebEngineWidgets)"
    required = "  find_package(Qt5 5.12 REQUIRED COMPONENTS Widgets WebEngineWidgets)\n"
    if lookup not in text or required not in text:
        print("[patch] qt-aad-helper: anchors not found, left unchanged")
        return
    text = text.replace(lookup, """# pyfreerdpnative: the Qt to use, visible in this directory only.
if(PYFREERDPNATIVE_QT_PREFIX)
  list(PREPEND CMAKE_PREFIX_PATH "${PYFREERDPNATIVE_QT_PREFIX}")
endif()
""" + lookup, 1)
    text = text.replace(required, """  find_package(Qt5 5.12 QUIET COMPONENTS Widgets WebEngineWidgets)
  if(NOT Qt5_FOUND)
    # pyfreerdpnative: an optional helper never fails the whole build.
    if(NOT Qt6_NOT_FOUND_MESSAGE)  # Qt sets it only when its config was found
      set(Qt6_NOT_FOUND_MESSAGE "no Qt6Config.cmake (Qt6_DIR=${Qt6_DIR}, PYFREERDPNATIVE_QT_PREFIX=${PYFREERDPNATIVE_QT_PREFIX})")
    endif()
    message(WARNING "freerdp-qt-aad-helper skipped: no Qt 6 (or Qt 5.12+) with "
                    "WebEngineWidgets. Qt 6: ${Qt6_NOT_FOUND_MESSAGE}")
    return()
  endif()
""", 1)
    with open(path, "w") as fh:
        fh.write(text)
    print("[patch] qt-aad-helper: Qt location scoped to its directory; optional")


def _patch_x264_encoder(src):
    """Select libx264 for software H.264 compression in the opt-in edition."""
    # 3.35 probes native codecs / OpenH264 before FFmpeg. Merely linking
    # x264 into avcodec would leave it unused by the RDP compressor.
    # Keep the changes inert if this checkout is reused for another edition.
    marker = "PYFREERDP_MEDIA_GPL"
    changes = [
        ("CMakeLists.txt", "add_library(freerdp-codecs OBJECT ${CODEC_SRCS})",
         """if(PYFREERDP_MEDIA_GPL)
  target_compile_definitions(freerdp-codecs PRIVATE PYFREERDP_MEDIA_GPL)
endif()"""),
        ("h264.c", "const H264_CONTEXT_SUBSYSTEM* subsystem = subSystems[i];",
         """#ifdef PYFREERDP_MEDIA_GPL
        if (h264->Compressor && !h264->hevc && !h264->hevc444 && !h264->hwAccel &&
            subsystem && (subsystem != &g_Subsystem_libavcodec))
            continue;
#endif"""),
        ("h264_ffmpeg.c", "sys->codecEncoder = avcodec_find_encoder(codecId);",
         """#ifdef PYFREERDP_MEDIA_GPL
            if (codecId == AV_CODEC_ID_H264)
                sys->codecEncoder = avcodec_find_encoder_by_name("libx264");
            else
#endif
                sys->codecEncoder = avcodec_find_encoder(codecId);"""),
    ]
    for filename, anchor, block in changes:
        path = os.path.join(src, "libfreerdp", "codec", filename)
        with open(path) as fh:
            text = fh.read()
        if marker in text:
            continue
        if text.count(anchor) != 1:
            raise SystemExit("Cannot select the media-gpl encoder in " + path)
        if filename != "h264_ffmpeg.c":
            block = anchor + "\n" + block
        with open(path, "w") as fh:
            fh.write(text.replace(anchor, block, 1))


def _patch_shadow_dpi(src):
    """Resolve the optional Win10 function with its correct 32-bit calling convention."""
    path = os.path.join(src, "server", "shadow", "Win", "win_shadow.c")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    old = "if (!SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) &&"
    if old not in text:
        return
    # Without a matching SDK prototype MSVC assumes cdecl. The x86 import
    # library exports the WINAPI spelling. Use WinPR's typed lookup, as the
    # Windows client does, and keep the original legacy fallback below it.
    if "#include <winpr/library.h>" not in text:
        text = text.replace("#include <winpr/print.h>",
                            "#include <winpr/cast.h>\n#include <winpr/library.h>\n"
                            "#include <winpr/print.h>", 1)
    code = """typedef BOOL(WINAPI* PyfrdpSetDpiContext)(DPI_AWARENESS_CONTEXT);
    const HMODULE user32 = GetModuleHandleW(L"user32.dll");
    const PyfrdpSetDpiContext setDpiContext = user32
        ? GetProcAddressAs(user32, "SetProcessDpiAwarenessContext", PyfrdpSetDpiContext)
        : nullptr;
    if ((!setDpiContext || !setDpiContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)) &&"""
    with open(path, "w") as fh:
        fh.write(text.replace(old, code, 1))


def _patch_camera_frameworks(src):
    """RDPECAM contributes Objective-C objects to the C freerdp-client target."""
    path = os.path.join(src, "channels", "rdpecam", "client", "avfoundation",
                        "CMakeLists.txt")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    anchor = "add_channel_client_subsystem_library("
    if "PYFRDP_FOUNDATION" in text or anchor not in text:
        return
    # FreeRDP 3.35.1 lists the video frameworks only. Link the dependencies
    # on the object library so they also reach the nested iFreeRDP build.
    block = """find_library(PYFRDP_FOUNDATION Foundation REQUIRED)
find_library(PYFRDP_COREFOUNDATION CoreFoundation REQUIRED)
list(APPEND ${MODULE_PREFIX}_LIBS ${PYFRDP_FOUNDATION} ${PYFRDP_COREFOUNDATION} objc)

"""
    with open(path, "w") as fh:
        fh.write(text.replace(anchor, block + anchor, 1))


def _patch_apple_channels(src):
    """Darwin has FD_CLOEXEC and SO_NOSIGPIPE instead of Linux socket flags."""
    path = os.path.join(src, "channels", "rdaccess", "client", "rdaccess_main.c")
    if os.path.isfile(path):
        with open(path) as fh:
            text = fh.read()
        old = "const int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);"
        if old in text:
            text = text.replace("#include <errno.h>", "#include <errno.h>\n#include <fcntl.h>")
            text = text.replace(old, """const int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    const int on = 1;
    if (fd >= 0 && (fcntl(fd, F_SETFD, FD_CLOEXEC) < 0 ||
                    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on)) < 0))
    {
        close(fd);
        return -1;
    }""")
            text = text.replace("MSG_DONTWAIT | MSG_NOSIGNAL", "MSG_DONTWAIT")
            with open(path, "w") as fh:
                fh.write(text)
    # WinPR dlopens this module. dyld needs an explicit sibling path.
    path = os.path.join(src, "winpr", "libwinpr", "ncrypt", "ncrypt_pkcs11.c")
    if os.path.isfile(path):
        with open(path) as fh:
            text = fh.read()
        if '"opensc-pkcs11.so"' in text:
            with open(path, "w") as fh:
                fh.write(text.replace('"opensc-pkcs11.so"', '"@loader_path/opensc-pkcs11.so"'))


def _patch_mobile_app_channels(src, platform_name):
    """Pass the channel policy to the app super-build's nested FreeRDP project."""
    path = os.path.join(src, "client", platform_name, "cmake", "ExternalFreeRDP.cmake")
    with open(path) as fh:
        text = fh.read()
    marker = "# pyfreerdpnative mobile channels"
    anchor = "set(FREERDP_EXTRA_CMAKE_ARGS"
    if marker in text:
        return
    if anchor not in text:
        raise SystemExit("Cannot find FreeRDP app options in " + path)
    lines = [anchor, "    " + marker]
    for name in ("RDACCESS", "RDPECI", "RDPEMSC", "RDPECAM"):
        for suffix in ("", "_CLIENT"):
            opt = "    -DCHANNEL_{0}{1}:BOOL=ON".format(name, suffix)
            if opt.strip() not in text:
                lines.append(opt)
    lines += ["    -DWITH_RDPECAM_GSTREAMER:BOOL=OFF", "    -DWITH_RDPECAM_MOVIE:BOOL=OFF"]
    with open(path, "w") as fh:
        fh.write(text.replace(anchor, "\n".join(lines), 1))


def patch_source_tree(src, host_os, profile, windows_shadow=None):
    """
    Fix upstream bugs in the fetched FreeRDP tree that would otherwise make a
    supported configuration fail to build.

    0. Everywhere: winpr's Objective-C BOOL guard, the webview AAD helper's
       missing thread library, and the Qt AAD helper's Qt lookup (scoped to
       its directory, optional) - see the three _patch_ functions.
    1. Windows shadow subsystem (server/shadow/Win): FreeRDP's top-level
       CMakeLists.txt does add_compile_definitions(NONAMELESSUNION), which
       renames the Windows SDK's anonymous unions to DUMMYUNIONNAME - but
       win_shadow.c and win_wds.c still use the nameless form (event.ki,
       variant.vt), so MSVC reports "'ki' is not a member of 'tagINPUT'".
       Dropping that define for this one directory makes the subsystem
       compile; named vs nameless unions have identical layout, so mixing
       the two across translation units is ABI-safe.
    """
    if host_os in ("Darwin", "iOS", "iOS-app"):
        _patch_apple_channels(src)
        _patch_camera_frameworks(src)
    if host_os in ("Android-app", "iOS-app"):
        _patch_mobile_app_channels(src, host_os.split("-")[0])
    # Upstream bugs the AAD helpers expose, on every platform.
    _patch_winpr_objc_bool(src)
    _patch_webview_helper_threads(src)
    _patch_qt_helper_scope(src)
    if host_os == "Windows-static-crt":
        _patch_msvc_static_crt_guard(src)
        return
    if host_os == "iOS-app":
        _patch_ios_openh264_flags(src)
        _patch_opus_download(src)
        return
    if host_os != "Windows" or profile != "full" or windows_shadow is False:
        return
    _patch_shadow_dpi(src)
    path = os.path.join(src, "server", "shadow", "Win", "CMakeLists.txt")
    if not os.path.isfile(path):
        return
    with open(path) as fh:
        text = fh.read()
    if "remove_definitions(-DNONAMELESSUNION)" in text:
        return
    anchor = "add_compile_definitions(WITH_SHADOW_WIN)"
    if anchor not in text:
        print("[patch] {0}: anchor not found, skipping NONAMELESSUNION "
              "fix".format(path))
        return
    note = (
        "# pyfreerdpnative: win_shadow.c / win_wds.c use the SDK's nameless unions"
        "\n# (event.ki, variant.vt); the project-wide NONAMELESSUNION define"
        "\n# renames them to DUMMYUNIONNAME, so drop it for this directory."
        "\nremove_definitions(-DNONAMELESSUNION)\n")
    text = text.replace(anchor, note + anchor, 1)
    with open(path, "w") as fh:
        fh.write(text)
    print("[patch] server/shadow/Win: dropped NONAMELESSUNION so the shadow "
          "subsystem compiles")


def build_host(src, prefix, jobs, profile, enable_channels=None,
               disable_channels=None, channels_enabled=True, arch="host",
               deps_prefix=None, executables=False, with_krb5=None,
               windows_shadow=None, webview=None, win_target="10",
               win_toolset=None, win_crt="auto", qt_aad=None, qt_prefix=None):
    require_tools(["cmake", "git"])
    host_os = platform.system()
    if host_os != "Windows" and arch not in (None, "", "host"):
        raise SystemExit("--arch is only supported for Windows host builds "
                         "(use --target android/ios for mobile).")
    if deps_prefix and not os.path.isdir(deps_prefix):
        raise SystemExit("--deps-prefix {0} does not exist; run "
                         "scripts/build_deps.py first".format(deps_prefix))
    build_dir = os.path.join(src, "build")
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    os.makedirs(build_dir)

    patch_source_tree(src, host_os, profile, windows_shadow)
    cfg_extra_toolset = []
    sdl = profile == "full" and sdl_available(host_os, deps_prefix)
    if host_os == "Windows" and win_target != "10" and sdl == "sdl3":
        sdl = False  # SDL3 audio and frontend here require a shared SDL3
    if profile == "full":
        print("[build] SDL client: {0}".format(
            "{0} (deprecated upstream)".format(sdl) if sdl == "sdl2"
            else sdl if sdl else "no (neither SDL3 nor SDL2 + ttf found)"))
        aad_opts, aad_decisions = aad_helper_options(
            host_os, profile, json_enabled=True, webview=webview,
            qt=qt_aad, qt_prefix=qt_prefix)
        for kind in AAD_HELPERS:
            print("[build] AAD {0} helper: {1}".format(kind, aad_decisions[kind]))
    else:
        aad_opts = aad_helper_options(host_os, profile, json_enabled=False)[0]
    opts = cmake_options_for(profile, host_os=host_os,
                             enable_channels=enable_channels,
                             disable_channels=disable_channels,
                             channels_enabled=channels_enabled,
                             deps_prefix=deps_prefix, executables=executables,
                             sdl=sdl, windows_shadow=windows_shadow,
                             webview=webview)
    opts += aad_opts
    build_host.windows_shadow = windows_shadow
    opts += host_dependency_probe(host_os, arch, deps_prefix)
    if host_os == "Windows":
        opts += windows_os_options(win_target, arch, win_toolset, win_crt)
        if win_target != "10" and (
                win_crt == "static" or (win_crt == "auto" and not win_toolset)):
            patch_source_tree(src, "Windows-static-crt", profile)
        if win_toolset:
            cfg_extra_toolset.append(win_toolset)
    krb_opts, krb_libdir = krb5_options(profile, host_os, "host", with_krb5)
    opts += krb_opts
    if host_os == "Linux" and "-DCHANNEL_RDPEAR_CLIENT=ON" in opts:
        if "-DWITH_KRB5=ON" not in krb_opts or not _pkg_config_has("mit-krb5"):
            raise SystemExit("rdpear requires MIT Kerberos on Linux")
        # The optional daemon is built only for an explicit RDPEAR request.
        # No service is started or installed on the build host.
        if profile == "full" and executables:
            opts += ["-DWITH_LSA4POSIX=ON", "-DWITH_RDPEAR_INPROC_FALLBACK=ON"]
    print("[build] Kerberos: {0}".format(
        "native SSPI (Windows)" if host_os == "Windows" else
        ("ON" if "-DWITH_KRB5=ON" in krb_opts else "OFF")))
    build_host.krb5_libdir = krb_libdir
    if deps_has_ffmpeg(deps_prefix):
        # cairo probe is irrelevant when swscale is used
        opts = [o for o in opts if not o.startswith("-DWITH_CAIRO=")]
        opts.append("-DWITH_CAIRO=OFF")
    opts = dedupe_defines(opts)
    extra = os.environ.get("PYFREERDP_EXTRA_CMAKE", "").split()
    env = deps_env(deps_prefix)

    opts = available_channel_options(src, dedupe_defines(opts + extra))
    cfg = ["cmake", "-S", src, "-B", build_dir,
           "-DCMAKE_INSTALL_PREFIX={0}".format(prefix)] + opts
    if any(o in ("-G", "-A") or o.startswith(("-G", "-A")) for o in extra):
        pass  # caller picked a generator via PYFREERDP_EXTRA_CMAKE
    elif host_os == "Windows":
        # Visual Studio generator: works without a vcvars shell, unlike
        # Ninja+cl, and cross-compiles x86 / ARM64 from an x64 host.
        vs_arch = WINDOWS_ARCHS[host_windows_arch(arch)][0]
        print("[build] Windows target: {0} (-A {1}){2}".format(
            host_windows_arch(arch), vs_arch,
            ", toolset {0}".format(cfg_extra_toolset[0])
            if cfg_extra_toolset else ""))
        cfg += ["-A", vs_arch]
        if cfg_extra_toolset:
            cfg += ["-T", cfg_extra_toolset[0]]
    elif usable_ninja():
        cfg += ["-G", "Ninja"]

    run(cfg, env=env)
    verify_selected_channels(build_dir, opts, host_os, deps_prefix)
    if deps_media_available(deps_prefix):
        verify_media_cache(build_dir, deps_prefix)
    if host_os != "Windows":
        verify_krb5_cache(build_dir, "-DWITH_KRB5=ON" in krb_opts)
    config = "Release" if profile == "full" else "MinSizeRel"
    run(["cmake", "--build", build_dir, "--config", config,
         "--parallel", str(jobs)], env=env)
    install = ["cmake", "--install", build_dir, "--config", config]
    if profile != "full" and host_os != "Windows":
        install.append("--strip")   # size: drop symbol tables
    run(install, env=env)
    if executables and host_os == "Windows" and PROFILE_SIDES[profile][0]:
        build_sample_client(src, prefix, host_os, arch, deps_prefix, jobs,
                            [o for o in opts if o.startswith(
                                ("-DCMAKE_TOOLCHAIN_FILE=", "-DVCPKG_",
                                 "-DCMAKE_PREFIX_PATH="))],
                            env)
    return prefix


def freerdp_source_version(src):
    """
    MAJOR.MINOR.REVISION of the FreeRDP source tree, the way its top-level
    CMakeLists.txt determines it: .source_tag (release tarballs), else
    `git describe`, else the RAW_VERSION_STRING default in CMakeLists.txt.
    """
    import re
    tag = os.path.join(src, ".source_tag")
    if os.path.isfile(tag):
        with open(tag) as fh:
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", fh.read())
            if m:
                return ".".join(m.groups())
    try:
        out = subprocess.check_output(["git", "-C", src, "describe", "--tags",
                                       "--abbrev=0"], stderr=subprocess.DEVNULL).decode()
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
        if m:
            return ".".join(m.groups())
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        with open(os.path.join(src, "CMakeLists.txt")) as fh:
            m = re.search(r'set\(RAW_VERSION_STRING\s+"(\d+)\.(\d+)\.(\d+)"', fh.read())
            if m:
                return ".".join(m.groups())
    except (OSError, IOError):
        pass
    return "3.0.0"


def build_sample_client(src, prefix, host_os, arch, deps_prefix, jobs,
                        toolchain_opts, env):
    """
    Build client/Sample (sfreerdp, the minimal reference client) as a
    standalone CMake project against the just-installed prefix.

    On Linux/macOS it is built in-tree by WITH_SAMPLE. On Windows upstream's
    client/CMakeLists.txt only adds it in the non-WIN32 branch (wfreerdp
    takes that slot), so we build it separately. client/Sample supports
    standalone builds via find_package(WinPR/FreeRDP/FreeRDP-Client), but
    3.32.2 forgets to include InstallFreeRDPDesktop.cmake (fixed in 3.33.1;
    kept for an older --ref), which is why
    CMAKE_PROJECT_sfreerdp_INCLUDE points at it.
    """
    sample_src = os.path.join(src, "client", "Sample")
    if not os.path.isdir(sample_src):
        print("[sample] client/Sample not present in this FreeRDP ref; skipping")
        return
    build_dir = os.path.join(src, "build-sample-client")
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    prefixes = [prefix] + ([deps_prefix] if deps_prefix else [])
    # The Windows version resource (cmake/WindowsDLLVersion.rc.in) needs the
    # RC_VERSION_* variables that FreeRDP's top-level CMakeLists.txt sets;
    # standalone it would render "FILEVERSION 1,0,0," and rc.exe fails
    # (RC2127). Feed the real FreeRDP version instead of the 1.0.0.0 default.
    version = freerdp_source_version(src)
    parts = (version.split(".") + ["0", "0", "0"])[:3]
    cfg = ["cmake", "-S", sample_src, "-B", build_dir,
           "-DCMAKE_BUILD_TYPE=Release",
           "-DCMAKE_INSTALL_PREFIX={0}".format(prefix),
           "-DCMAKE_PREFIX_PATH={0}".format(";".join(prefixes)),
           "-DCMAKE_PROJECT_sfreerdp_INCLUDE={0}".format(
               os.path.join(src, "cmake", "InstallFreeRDPDesktop.cmake")),
           "-DFREERDP_DEFAULT_PROJECT_VERSION={0}".format(".".join(parts)),
           "-DRC_VERSION_PATCH=0",
           "-DRC_VERSION_VENDOR=FreeRDP",
           "-DRC_VERSION_PRODUCT=FreeRDP",
           "-DRC_VERSION_DESCRIPTION=FreeRDP sample client (sfreerdp)",
           "-DRC_VERSION_YEAR={0}".format(__import__("datetime").date.today().year)]
    cfg += [o for o in toolchain_opts if not o.startswith("-DCMAKE_PREFIX_PATH=")]
    cfg = dedupe_defines(cfg)
    if host_os == "Windows":
        cfg += ["-A", WINDOWS_ARCHS[host_windows_arch(arch)][0]]
    elif usable_ninja():
        cfg += ["-G", "Ninja"]
    if host_os == "Linux" and deps_prefix:
        cfg.append("-DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,{0}".format(
            os.path.join(deps_prefix, "lib")))
    print("[sample] building the sample client (sfreerdp) against {0}".format(prefix))
    run(cfg, env=env)
    run(["cmake", "--build", build_dir, "--config", "Release",
         "--parallel", str(jobs)], env=env)
    run(["cmake", "--install", build_dir, "--config", "Release"], env=env)


def verify_krb5_cache(build_dir, expect_on):
    """After configure: WITH_KRB5 resolved as intended (and a flavour found)."""
    vals = {}
    with open(os.path.join(build_dir, "CMakeCache.txt")) as fh:
        for line in fh:
            if ":" in line and "=" in line and not line.startswith(("#", "//")):
                k, _, rest = line.strip().partition(":")
                vals[k] = rest.partition("=")[2]
    on = vals.get("WITH_KRB5", "").upper() in ("ON", "TRUE", "1")
    if on != expect_on:
        raise SystemExit("[verify] WITH_KRB5 resolved {0}, expected {1}".format(
            vals.get("WITH_KRB5"), "ON" if expect_on else "OFF"))
    if on:
        flavour = vals.get("KRB5_FLAVOUR") or (
            "MIT" if vals.get("KRB5_MIT_FOUND", "").upper() in ("1", "TRUE")
            else "?")
        print("[verify] Kerberos: WITH_KRB5=ON ({0} {1})".format(
            flavour, vals.get("KRB5_VERSION", "")))
    else:
        print("[verify] Kerberos: WITH_KRB5=OFF")


def verify_media_cache(build_dir, deps_prefix=None):
    """After configure: the media components the prefix provides really got
    detected and enabled (and nothing else was silently turned on)."""
    cache = os.path.join(build_dir, "CMakeCache.txt")
    vals = {}
    with open(cache) as fh:
        for line in fh:
            if ":" in line and "=" in line and not line.startswith(("#", "//")):
                k, _, rest = line.strip().partition(":")
                vals[k] = rest.partition("=")[2]

    def on(k):
        return vals.get(k, "").upper() in ("ON", "TRUE", "1")

    def found(k):
        v = vals.get(k, "")
        return bool(v) and not v.endswith("-NOTFOUND")

    problems = []
    want_ff = deps_has_ffmpeg(deps_prefix)
    want_oh = deps_has_openh264(deps_prefix)
    if deps_has(deps_prefix, "x264") and not (on("PYFREERDP_MEDIA_GPL") and on("WITH_VIDEO_FFMPEG")):
        problems.append("media-gpl requires the FFmpeg video backend")
    for k in ("WITH_FFMPEG", "WITH_DSP_FFMPEG", "WITH_SWSCALE"):
        if on(k) != want_ff:
            problems.append("{0}={1} (expected {2})".format(
                k, vals.get(k), "ON" if want_ff else "OFF"))
    if want_ff:
        for k in ("AVCODEC_LIBRARIES", "SWSCALE_LIBRARIES"):
            if not found(k):
                problems.append("{0}=<missing>".format(k))
    if on("WITH_OPENH264") != want_oh:
        problems.append("WITH_OPENH264={0} (expected {1})".format(
            vals.get("WITH_OPENH264"), "ON" if want_oh else "OFF"))
    if want_oh and not found("OPENH264_LIBRARY"):
        problems.append("OPENH264_LIBRARY=<missing>")
    if problems:
        raise SystemExit("\nMedia dependencies not picked up by CMake: {0}\n"
                         "Check that --deps-prefix contains lib/pkgconfig/"
                         "{{libavcodec,libswscale,openh264}}.pc".format(problems))
    print("[verify] media: FFmpeg {0}, OpenH264 {1}".format(
        vals.get("AVCODEC_VERSION", "?") if want_ff else "off",
        vals.get("OPENH264_LIBRARY", "?") if want_oh else "off"))


# Library families we expect after install for each profile, used to
# verify the build actually produced what the user asked for.
EXPECTED_LIBS = {
    "full": ["freerdp", "freerdp-client", "freerdp-server",
             "freerdp-shadow", "winpr"],
    "client-only": ["freerdp", "freerdp-client", "winpr"],
    "server-only": ["freerdp", "freerdp-server", "winpr"],
    "minimal": ["freerdp", "freerdp-client", "freerdp-server", "winpr"],
}


# FreeRDP installs loadable modules (proxy plugins, SDL client helpers,
# ...) into <libdir>/freerdp<major>/. Channels themselves are compiled into
# libfreerdp-client/-server in 3.x and never show up here, but keep the
# subdirectory so anything that does land there is shipped with the same
# layout.
PLUGIN_SUBDIR_GLOB = "freerdp[0-9]*"


def _shared_lib_ext(sysname):
    if sysname == "Windows":
        return ".dll"
    if sysname == "Darwin":
        return ".dylib"
    return ".so"


# MSVC runtime / UCRT DLLs. FreeRDP's CMakeCPack.cmake installs these into
# <prefix>/bin via InstallRequiredSystemLibraries, and on a cross build it
# picks the *host* toolchain's copies (x64 vcruntime140_1.dll in an arm64
# install). They belong to the VC++ redistributable, not to us.
_MSVC_CRT_PREFIXES = ("msvcp", "vcruntime", "concrt", "vcomp", "vccorlib",
                      "mfc", "ucrtbase", "api-ms-", "ext-ms-")


def _is_msvc_crt_dll(filename):
    return filename.lower().startswith(_MSVC_CRT_PREFIXES)


def collect_host_artifacts(prefix, static=False):
    """
    Return a list of (path, relative_subdir) tuples.

    relative_subdir is "" for core libraries and e.g. "freerdp3" for
    loadable modules, so install_into_package() keeps the layout FreeRDP
    expects when it resolves addins.
    """
    sysname = platform.system()
    ext = _shared_lib_ext(sysname)
    candidates = []

    if sysname == "Windows" and static:
        # Fully static build (--win-target 7/8.1 without --win-toolset):
        # there are no DLLs, only .lib archives under lib/.
        for sub in ("lib", "lib64"):
            d = os.path.join(prefix, sub)
            if os.path.isdir(d):
                for p in glob.glob(os.path.join(d, "*.lib")):
                    candidates.append((p, ""))
        return candidates

    if sysname == "Windows":
        for p in glob.glob(os.path.join(prefix, "bin", "*.dll")):
            if _is_msvc_crt_dll(os.path.basename(p)):
                print("[collect] skipping CRT runtime {0}".format(
                    os.path.basename(p)))
                continue
            candidates.append((p, ""))
        # Loadable modules on Windows: FREERDP_PLUGIN_PATH is "." there, so
        # the proxy modules install to <prefix>/proxy/ (Linux uses
        # lib/freerdp3/proxy/). Search both that and bin/freerdp<N>/.
        bindir = os.path.join(prefix, "bin")
        module_roots = [(d, bindir) for d in
                        glob.glob(os.path.join(bindir, PLUGIN_SUBDIR_GLOB))]
        module_roots += [(d, prefix) for d in
                         (os.path.join(prefix, "proxy"),
                          os.path.join(prefix, "extensions"))]
        module_roots += [(d, prefix) for d in
                         glob.glob(os.path.join(prefix, PLUGIN_SUBDIR_GLOB))]
        seen_dirs = set()
        for d, base in module_roots:
            if not os.path.isdir(d) or d in seen_dirs:
                continue
            seen_dirs.add(d)
            for root, _dirs, files in os.walk(d):
                rel = os.path.relpath(root, base)
                for fn in files:
                    if fn.lower().endswith(".dll") and not _is_msvc_crt_dll(fn):
                        candidates.append((os.path.join(root, fn), rel))
        return candidates

    for sub in ("lib", "lib64"):
        d = os.path.join(prefix, sub)
        if not os.path.isdir(d):
            continue
        for p in glob.glob(os.path.join(d, "*{0}*".format(ext))):
            if os.path.isfile(p) or os.path.islink(p):
                candidates.append((p, ""))
        for pd in glob.glob(os.path.join(d, PLUGIN_SUBDIR_GLOB)):
            if not os.path.isdir(pd):
                continue
            # Walk recursively: proxy modules sit in freerdp3/proxy/.
            for root, _dirs, files in os.walk(pd):
                rel = os.path.relpath(root, d)
                for fn in files:
                    if ext in fn:
                        candidates.append((os.path.join(root, fn), rel))
    return candidates


def verify_artifacts(artifacts, profile, host_os=None, windows_shadow=False,
                     static=False):
    """
    Assert that every library family the profile promised actually exists.
    Prevents shipping a wheel where CMake silently dropped server support
    because a dep was missing. (Channel presence is checked separately,
    right after configure, by verify_channel_cache().)
    """
    core_names = [os.path.basename(p).lower()
                  for p, sub in artifacts if not sub]
    want = expected_libs(profile, host_os or platform.system(),
                         windows_shadow=windows_shadow)
    missing = []
    for stem in want:
        if not any(stem in n for n in core_names):
            missing.append(stem)
    if missing:
        raise SystemExit(
            "\nBuild profile '{0}' promised these library families "
            "but they're missing from the install: {1}\n"
            "Found: {2}\n"
            "This usually means a CMake feature was silently disabled "
            "because a dependency was missing. Check the configure output "
            "above for 'Could NOT find ...' messages and install the "
            "corresponding -dev packages.".format(
                profile, missing, sorted(set(core_names))))
    print("[verify] core libraries present: {0}".format(want))

    if platform.system() == "Windows" and static:
        print("[verify] static archives: {0}".format(
            ", ".join(sorted(core_names))))
        return
    if platform.system() == "Windows":
        machines = {}
        for p, _sub in artifacts:
            if p.lower().endswith(".dll"):
                machines.setdefault(pe_machine(p), []).append(
                    os.path.basename(p))
        if len(machines) > 1:
            raise SystemExit(
                "\nStaged DLLs have mixed architectures: {0}".format(
                    dict((hex(k), v) for k, v in machines.items())))
        print("[verify] all DLLs share PE machine type {0}".format(
            ", ".join(hex(m) for m in machines)))


def _ensure_patchelf():
    """
    Return a path to a working `patchelf`. Try PATH first, then install the
    PyPI wheel (which ships a static binary) into the running interpreter.
    """
    if have("patchelf"):
        return "patchelf"
    print("[rpath] patchelf not on PATH - installing the PyPI package")
    for extra in ([], ["--break-system-packages"], ["--user"]):
        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "--quiet",
                 "patchelf"] + extra,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            break
        except subprocess.CalledProcessError:
            continue
    import sysconfig
    for d in (sysconfig.get_path("scripts"),
              os.path.join(os.path.expanduser("~"), ".local", "bin")):
        cand = os.path.join(d or "", "patchelf")
        if d and os.path.isfile(cand):
            return cand
    if have("patchelf"):
        return "patchelf"
    raise SystemExit(
        "patchelf is required to make the staged .so files relocatable "
        "(RUNPATH=$ORIGIN). Install it with `pip install patchelf` or "
        "`apt-get install patchelf` and re-run.")


def _macho_rpaths(path):
    """LC_RPATH entries of a Mach-O file, exactly (not a substring search)."""
    out = subprocess.check_output(["otool", "-l", path]).decode(errors="replace")
    rpaths, in_rpath = [], False
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("cmd "):
            in_rpath = s == "cmd LC_RPATH"
        elif in_rpath and s.startswith("path "):
            rpaths.append(s.split("path ", 1)[1].rsplit(" (offset", 1)[0])
    return rpaths


def _macho_add_rpath(path, want, replace_prefix=None):
    """
    Add an LC_RPATH. If the header has no spare room ("can't be redone"),
    fall back to rewriting an existing entry starting with replace_prefix
    (e.g. FreeRDP's own @loader_path/../lib) to the wanted value.
    """
    have = _macho_rpaths(path)
    if want in have:
        return True
    r = subprocess.run(["install_name_tool", "-add_rpath", want, path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode == 0:
        return True
    for old in have:
        if replace_prefix and old.startswith(replace_prefix):
            r2 = subprocess.run(["install_name_tool", "-rpath", old, want, path],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if r2.returncode == 0:
                return True
    print("[rpath] warning: could not set rpath {0} on {1}: {2}".format(
        want, path, r.stderr.decode(errors="replace").strip()[-200:]))
    return False


# Libraries every Linux system provides (the manylinux policy's allow-list,
# essentially): anything a staged library needs that is NOT in this set is
# copied into _libs so the package works on machines that lack it - libcjson
# and ICU (winpr, FreeRDP 3.31+), OpenSSL, ALSA, udev, xkbcommon, libffi...
LINUX_BASELINE_LIBS = (
    # EXACTLY auditwheel's manylinux_2_28/2_39 lib_whitelist (matched by
    # prefix), plus the dynamic loader. Anything else - including the wider
    # X11 family (libxcb, libXau, libXfixes, libXrandr, libXi ...) that a
    # first draft of this list wrongly treated as baseline - is vendored,
    # otherwise auditwheel reports it as external and the wheel fails its
    # manylinux audit.
    "ld-linux", "linux-vdso",
    "libc.so", "libm.so", "libdl.so", "libpthread.so", "librt.so",
    "libutil.so", "libresolv.so", "libnsl.so", "libanl.so", "libmvec.so",
    "libatomic.so", "libgcc_s.so", "libstdc++.so", "libexpat.so", "libz.so",
    "libX11.so", "libXext.so", "libXrender.so", "libICE.so", "libSM.so",
    "libGL.so", "libgobject-2.0.so", "libgthread-2.0.so", "libglib-2.0.so",
)


def smartcard_libdirs(deps_prefix, host_os):
    """Native runtime search paths, never the build host during cross builds."""
    dirs = []
    if deps_prefix:
        dirs += [os.path.join(deps_prefix, d) for d in ("lib", "lib64")]
    if host_os == "Linux":
        if have("pkg-config"):
            try:
                dirs.append(subprocess.check_output(
                    [tool_path("pkg-config"), "--variable=libdir", "libpcsclite"],
                    stderr=subprocess.DEVNULL).decode().strip())
            except (OSError, subprocess.CalledProcessError):
                pass
        dirs += ["/usr/lib/" + platform.machine() + "-linux-gnu", "/usr/lib64", "/usr/lib"]
    elif host_os == "Darwin" and have("brew"):
        try:
            prefix = subprocess.check_output(["brew", "--prefix", "opensc"],
                                             stderr=subprocess.DEVNULL).decode().strip()
            dirs.append(os.path.join(prefix, "lib"))
        except (OSError, subprocess.CalledProcessError):
            pass
    return [d for d in dirs if d and os.path.isdir(d)]


def stage_smartcard_modules(out_dir, host_os, dirs):
    """PC/SC and OpenSC are opened by name. They are invisible to ldd/otool."""
    if host_os not in ("Linux", "Darwin"):
        return

    def copy_module(name, required=True, alternatives=()):
        for d in dirs:
            for sub in ("", "pkcs11", "opensc"):
                for candidate in (name,) + alternatives:
                    src = os.path.join(d, sub, candidate)
                    if os.path.isfile(src):
                        shutil.copy2(os.path.realpath(src), os.path.join(out_dir, name))
                        print("[deps] staged {0}".format(name))
                        return
        if required:
            raise SystemExit("Missing {0} in {1}. Install OpenSC and pcsc-lite, "
                             "or use --disable-channel smartcard.".format(name, dirs))

    variants = ("opensc-pkcs11.dylib",) if host_os == "Darwin" else ()
    copy_module("opensc-pkcs11.so", alternatives=variants)
    if host_os == "Linux":
        copy_module("libpcsclite.so.1")
        # Newer pcsc-lite splits its implementation from the dispatch library.
        copy_module("libpcsclite_real.so.1", required=False)


def vendor_linux_system_libs(out_dir):
    """
    Make a Linux package self-contained: for every ELF in out_dir, resolve
    its NEEDED libraries with ldd and copy in the ones that are not part of
    the baseline system and not already staged. Repeats until nothing new
    appears (a vendored lib can itself need vendoring). Runs on the native
    runner, so the copied libraries are the right architecture - unlike an
    after-the-fact repair on a different machine.
    """
    def is_baseline(name):
        return any(name.startswith(b) for b in LINUX_BASELINE_LIBS)

    def elf_files():
        # Shared libraries only. Executables such as sdl-freerdp (WebKitGTK
        # -> GTK -> pango -> libthai ...) or xfreerdp pull in the desktop
        # stack, which cannot sensibly be vendored and must come from the
        # system the program runs on. The libraries - what Python actually
        # loads - are what must be self-contained.
        for fn in os.listdir(out_dir):
            p = os.path.join(out_dir, fn)
            if ".so" not in fn or not os.path.isfile(p) or os.path.islink(p):
                continue
            try:
                with open(p, "rb") as fh:
                    if fh.read(4) == b"\x7fELF":
                        yield p
            except OSError:
                pass

    # Prefer the selected prefix's staged binaries to identically named
    # system FFmpeg libraries, even before the final $ORIGIN rewrite.
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = os.pathsep.join([out_dir] + (
        [env["LD_LIBRARY_PATH"]] if env.get("LD_LIBRARY_PATH") else []))
    copied = []
    for _round in range(6):
        added = 0
        have = set(os.listdir(out_dir))
        missing = set()
        for p in list(elf_files()):
            try:
                out = subprocess.check_output(["ldd", p], env=env, stderr=subprocess.STDOUT
                                              ).decode(errors="replace")
            except subprocess.CalledProcessError:
                continue
            for line in out.splitlines():
                if "=>" not in line:
                    continue
                name, _, rest = line.strip().partition(" => ")
                path = rest.split(" (")[0].strip()
                if path == "not found" and name not in have:
                    missing.add(name)
                if not path.startswith("/") or not os.path.exists(path):
                    continue
                if name in have or is_baseline(name):
                    continue
                if os.path.dirname(os.path.realpath(path)) == os.path.realpath(out_dir):
                    continue
                shutil.copy2(os.path.realpath(path), os.path.join(out_dir, name))
                os.chmod(os.path.join(out_dir, name), 0o755)
                have.add(name)
                copied.append(name)
                added += 1
        if not added:
            if missing:
                raise SystemExit("Unresolved native dependencies: " + ", ".join(sorted(missing)))
            break
    if copied:
        print("[vendor] copied {0} system librar{1} into the package: {2}".format(
            len(copied), "y" if len(copied) == 1 else "ies",
            ", ".join(sorted(copied))))
    return copied


def _fix_rpath(out_dir):
    """
    FreeRDP installs its libraries with RUNPATH '$ORIGIN/../lib:$ORIGIN/..'
    (cmake/ConfigureRPATH.cmake forces CMAKE_INSTALL_RPATH as an INTERNAL
    cache entry, and CMake's install step strips any -rpath we add through
    linker flags). That is right inside an install prefix but wrong once
    the files sit flat in pyfreerdpnative/_libs/: dlopen('.../_libs/
    libfreerdp-client3.so.3') can't find libfreerdp3.so.3 next to it.

    Rewrite every staged shared object so it looks in its own directory
    (and, for modules in subdirectories, back up to the _libs root).
    """
    sysname = platform.system()
    if sysname == "Windows":
        return  # DLLs resolve siblings from their own directory already
    fixed = 0
    for root, _dirs, files in os.walk(out_dir):
        rel = os.path.relpath(out_dir, root)          # "." or "../.."
        for fn in files:
            path = os.path.join(root, fn)
            if os.path.islink(path):
                continue
            if sysname == "Linux":
                if ".so" not in fn:
                    continue
                rpath = "$ORIGIN" if rel == "." else "$ORIGIN:$ORIGIN/" + rel
                subprocess.check_call([_ensure_patchelf(), "--set-rpath",
                                       rpath, path])
                fixed += 1
            elif sysname == "Darwin":
                if not fn.endswith(".dylib") and ".so" not in fn:
                    continue
                want = ("@loader_path" if rel == "."
                        else "@loader_path/" + rel)
                _macho_add_rpath(path, want, replace_prefix="@loader_path/")
                fixed += 1
    print("[rpath] made {0} shared objects relocatable ({1})".format(
        fixed, "$ORIGIN" if sysname == "Linux" else "@loader_path"))


def verify_loadable(out_dir, profile, arch="host"):
    """
    Do exactly what pyfreerdpnative's tests do: ctypes-load the staged client and
    server libraries by absolute path, cold, in a fresh interpreter, without
    loading their dependencies first and without LD_LIBRARY_PATH.
    """
    sysname = platform.system()
    if sysname == "Windows" and host_windows_arch(arch) != \
            host_windows_arch("host"):
        print("[verify] cross-compiled Windows target; skipping load test")
        return
    want_client, want_server = PROFILE_SIDES[profile]
    stems = ["winpr3", "freerdp3"]
    if want_client:
        stems.append("freerdp-client3")
    if want_server:
        stems.append("freerdp-server3")
    ext = _shared_lib_ext(sysname)
    code = r'''
import ctypes, glob, os, sys
out, ext, stems = sys.argv[1], sys.argv[2], sys.argv[3:]
if sys.platform == "win32":
    os.add_dll_directory(out)
for stem in stems:
    cands = sorted(p for p in glob.glob(os.path.join(out, "*" + stem + "*"))
                   if ext in os.path.basename(p) and os.path.isfile(p))
    if not cands:
        sys.exit("no file for %s in %s" % (stem, out))
    path = cands[0]
    try:
        ctypes.CDLL(path)
    except OSError as e:
        sys.exit("FAILED to load %s: %s" % (path, e))
    print("[verify] loads cold: %s" % os.path.basename(path))
'''
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
              "DYLD_FALLBACK_LIBRARY_PATH"):
        env.pop(k, None)
    subprocess.check_call([sys.executable, "-c", code, out_dir, ext]
                          + stems, env=env)


# ---------------------------------------------------------------------------
# Windows: bundle the third-party DLLs the FreeRDP DLLs import
# ---------------------------------------------------------------------------

# Never copy these: the Universal CRT / VC++ runtime ship with Windows or
# the VC++ redistributable (and with Python itself), and vcpkg's per-triplet
# bin/ can even contain a wrong-architecture copy (x64 vcruntime140_1.dll in
# arm64-windows).
_WIN_SYSTEM_DLL_PREFIXES = ("api-ms-", "ext-ms-", "ucrtbase", "vcruntime",
                            "msvcp", "msvcr", "concrt", "kernel32", "user32",
                            "advapi32", "ws2_32", "crypt32", "secur32",
                            "ntdll", "ole32", "oleaut32", "shell32", "gdi32",
                            "winmm", "iphlpapi", "bcrypt", "ncrypt", "rpcrt4",
                            "shlwapi", "setupapi", "cfgmgr32", "dbghelp",
                            "winspool", "wtsapi32", "userenv", "credui",
                            "netapi32", "mpr", "version", "comdlg32",
                            "d3d11", "dxgi", "mf", "mfplat", "mfreadwrite",
                            "mfuuid", "strmiids", "ksuser", "avrt", "wsock32",
                            "python")


def pe_imports(path):
    """Return the DLL names imported by a PE file (pure-Python parser)."""
    import struct
    with open(path, "rb") as fh:
        data = fh.read()
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_off:pe_off + 4] != b"PE\0\0":
        raise ValueError("not a PE file: {0}".format(path))
    coff = pe_off + 4
    nsections = struct.unpack_from("<H", data, coff + 2)[0]
    opt_size = struct.unpack_from("<H", data, coff + 16)[0]
    opt = coff + 20
    magic = struct.unpack_from("<H", data, opt)[0]
    dd_off = opt + (112 if magic == 0x20B else 96)   # PE32+ vs PE32
    imp_rva = struct.unpack_from("<I", data, dd_off + 8)[0]  # dir[1]
    if not imp_rva:
        return []
    sections = []
    sec = opt + opt_size
    for i in range(nsections):
        vsize, va, rawsize, raw = struct.unpack_from("<IIII", data,
                                                     sec + i * 40 + 8)
        sections.append((va, max(vsize, rawsize), raw))

    def rva2off(rva):
        for va, size, raw in sections:
            if va <= rva < va + size:
                return rva - va + raw
        raise ValueError("bad RVA {0:#x} in {1}".format(rva, path))

    names = []
    desc = rva2off(imp_rva)
    while True:
        name_rva = struct.unpack_from("<I", data, desc + 12)[0]
        if not name_rva:
            break
        off = rva2off(name_rva)
        end = data.index(b"\0", off)
        names.append(data[off:end].decode("ascii", "replace"))
        desc += 20
    return names


def pe_machine(path):
    import struct
    with open(path, "rb") as fh:
        data = fh.read(4096)
    off = struct.unpack_from("<I", data, 0x3C)[0]
    return struct.unpack_from("<H", data, off + 4)[0]


def _vcpkg_bin_dir(arch):
    vcpkg = (os.environ.get("VCPKG_ROOT")
             or os.environ.get("VCPKG_INSTALLATION_ROOT"))
    if not vcpkg:
        return None
    triplet = os.environ.get("VCPKG_DEFAULT_TRIPLET",
                             WINDOWS_ARCHS[host_windows_arch(arch)][1])
    d = os.path.join(vcpkg, "installed", triplet, "bin")
    return d if os.path.isdir(d) else None


def bundle_windows_runtime_deps(out_dir, arch="host", deps_prefix=None,
                                roots=None):
    """
    Walk the import tables of the staged FreeRDP DLLs and copy every
    third-party DLL they (transitively) need from vcpkg's bin/ into
    out_dir, so the directory is loadable as-is. System and CRT DLLs are
    skipped; anything copied must have the same PE machine type as the
    FreeRDP DLLs.
    """
    src_dirs = [d for d in (os.path.join(deps_prefix, "bin") if deps_prefix
                            else None, _vcpkg_bin_dir(arch))
                if d and os.path.isdir(d)]
    if not src_dirs:
        print("[deps] no vcpkg/deps bin dir found; not bundling runtime DLLs")
        return
    src_dir = ", ".join(src_dirs)
    available = {}
    for d in src_dirs:
        for fn in os.listdir(d):
            if fn.lower().endswith(".dll"):
                available.setdefault(fn.lower(), os.path.join(d, fn))

    staged = [os.path.join(out_dir, f) for f in os.listdir(out_dir)
              if f.lower().endswith((".dll", ".exe"))]
    if not staged:
        return
    want_machine = pe_machine(staged[0])

    queue = list(roots) if roots else list(staged)
    seen = set(os.path.basename(p).lower() for p in staged)
    copied = []
    while queue:
        dll = queue.pop()
        for dep in pe_imports(dll):
            dep_l = dep.lower()
            if dep_l in seen or dep_l.startswith(_WIN_SYSTEM_DLL_PREFIXES):
                continue
            seen.add(dep_l)
            src_path = available.get(dep_l)
            if not src_path:
                # Not in vcpkg: assume it's a Windows system DLL.
                continue
            if pe_machine(src_path) != want_machine:
                raise SystemExit(
                    "[deps] {0} in {1} has the wrong architecture for this "
                    "build".format(dep, src_dir))
            dst = os.path.join(out_dir, os.path.basename(src_path))
            shutil.copy2(src_path, dst)
            copied.append(os.path.basename(src_path))
            queue.append(dst)
    print("[deps] bundled {0} runtime DLL(s) from {1}: {2}".format(
        len(copied), src_dir, ", ".join(sorted(copied)) or "none"))


def _elf_needed(path):
    out = subprocess.check_output(["readelf", "-d", path]).decode(
        errors="replace")
    needed = []
    for line in out.splitlines():
        if "(NEEDED)" in line and "[" in line:
            needed.append(line[line.index("[") + 1:line.rindex("]")])
    return needed


def _macho_deps(path):
    out = subprocess.check_output(["otool", "-L", path]).decode(
        errors="replace")
    deps = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if line and " (" in line:
            deps.append(line.split(" (")[0])
    return deps


def _macho_local_dep(ref, origin):
    """Resolve Homebrew imports in the source keg before flattening into _libs."""
    if ref.startswith(("/opt/homebrew/", "/usr/local/")):
        return ref if os.path.isfile(ref) else None
    if not ref.startswith(("@loader_path/", "@rpath/")):
        return None
    directory = os.path.dirname(origin)
    token, suffix = ref.split("/", 1)
    roots = [directory]
    if token == "@rpath":
        # Homebrew dylibs can use @rpath for siblings (e.g. libbrotlidec
        # imports libbrotlicommon this way) or refer to a different keg.
        for entry in _macho_rpaths(origin):
            if entry.startswith(("/opt/homebrew/", "/usr/local/")):
                roots.append(entry)
            elif entry == "@loader_path" or entry.startswith("@loader_path/"):
                roots.append(entry.replace("@loader_path", directory, 1))
    for root in roots:
        path = os.path.normpath(os.path.join(root, suffix))
        if os.path.isfile(path) and not path.startswith(("/usr/lib/", "/System/")):
            return path
    return None


def bundle_unix_runtime_deps(out_dir, deps_prefix, roots=None,
                             extra_libdirs=None, extra_allow=None):
    """
    Linux/macOS counterpart of bundle_windows_runtime_deps(): walk the
    dynamic dependencies of everything staged in out_dir and copy the ones
    that live in <deps_prefix>/lib (libavcodec, libopenh264, libusb-1.0,
    ...) next to them. System libraries are left alone. On macOS the
    install names of the copied dylibs, and every reference to them, are
    rewritten to @rpath/<name> so @loader_path resolution works.
    """
    sysname = platform.system()
    if not deps_prefix and not extra_libdirs and sysname != "Darwin":
        return
    libdirs = [d for d in ((os.path.join(deps_prefix, "lib"),
                            os.path.join(deps_prefix, "lib64"))
                           if deps_prefix else ())
               if os.path.isdir(d)]
    available = {}
    for d in libdirs:
        for fn in os.listdir(d):
            available[fn] = os.path.join(d, fn)
    # Extra directories (system krb5) are searched only for an allowlist so
    # we never accidentally vendor glibc or other base libraries.
    for d in (extra_libdirs or []):
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            if any(fn.startswith(p) for p in (extra_allow or ())):
                available.setdefault(fn, os.path.join(d, fn))

    def staged_files():
        return [os.path.join(r, f) for r, _d, fs in os.walk(out_dir)
                for f in fs if not os.path.islink(os.path.join(r, f))]

    # Resolve relative install names against the importing file's original
    # directory even after it has been copied into the package.
    origins = {}
    queue = list(roots) if roots else staged_files()
    seen = set(os.path.basename(p) for p in staged_files())
    copied = []
    while queue:
        f = queue.pop()
        if sysname == "Linux":
            if ".so" not in os.path.basename(f) and not os.access(f, os.X_OK):
                continue
            try:
                deps = _elf_needed(f)
            except subprocess.CalledProcessError:
                continue
        else:
            if not (f.endswith(".dylib") or ".so" in f or os.access(f, os.X_OK)):
                continue
            try:
                refs = _macho_deps(f)
                for ref in refs:
                    name = os.path.basename(ref)
                    if name in seen or name in available:
                        continue
                    resolved = _macho_local_dep(ref, origins.get(f, f))
                    if resolved:
                        available[name] = resolved
                deps = [os.path.basename(d) for d in refs]
            except subprocess.CalledProcessError:
                continue
        for dep in deps:
            if dep in seen or dep not in available:
                continue
            seen.add(dep)
            srcp = os.path.realpath(available[dep])
            dst = os.path.join(out_dir, dep)
            shutil.copy2(srcp, dst)
            origins[dst] = srcp
            copied.append(dep)
            queue.append(dst)
    print("[deps] bundled {0} runtime libraries from {1}: {2}".format(
        len(copied), deps_prefix, ", ".join(sorted(copied)) or "none"))

    if sysname == "Darwin":
        # Normalise install names: every reference into deps_prefix (or
        # to a bare @rpath name) must point at @rpath/<basename>.
        for f in staged_files():
            if not (f.endswith((".dylib", ".so")) or os.access(f, os.X_OK)):
                continue
            try:
                refs = _macho_deps(f)
            except subprocess.CalledProcessError:
                continue
            for ref in refs:
                base = os.path.basename(ref)
                if (base not in seen and ref.startswith(("@rpath/", "@loader_path/"))
                        and base.endswith(".dylib")):
                    raise SystemExit("[deps] missing {0} imported by {1}".format(ref, f))
                if base in seen and ref != "@rpath/" + base and (
                        ref.startswith(("/opt/homebrew/", "/usr/local/"))
                        or (deps_prefix and ref.startswith(deps_prefix))
                        or any(ref.startswith(d) for d in (extra_libdirs or []))
                        or not ref.startswith("/")):
                    subprocess.check_call(["install_name_tool", "-change", ref,
                                           "@rpath/" + base, f])
            if f.endswith(".dylib") and os.path.basename(f) in copied:
                subprocess.check_call(["install_name_tool", "-id",
                                       "@rpath/" + os.path.basename(f), f])


def expected_executables(profile, host_os, windows_shadow=None):
    """
    Executables the full profile MUST produce on this platform (server tools
    the user asked to always have). Failure to stage any of these fails the
    build, so a silently-dropped WITH_SAMPLE/WITH_PROXY/WITH_SHADOW is caught.
    """
    if profile != "full" or host_os not in ("Linux", "Darwin", "Windows"):
        return []
    shadow, proxy, sample, tools = FULL_PLATFORM[host_os]
    if host_os == "Windows" and windows_shadow is False:
        shadow = False
    exe = []
    if sample:
        exe += ["sfreerdp-server"]        # sample RDP server
        exe += ["sfreerdp"]               # sample RDP client (client/Sample)
    if proxy:
        exe += ["freerdp-proxy"]          # RDP proxy server
    if shadow:
        exe += ["freerdp-shadow-cli"]     # shadow / screen-sharing server
    if tools:
        exe += ["winpr-makecert", "winpr-hash"]
    if host_os == "Linux":
        exe += ["xfreerdp", "wlfreerdp"]  # X11 + Wayland clients
    elif host_os == "Windows":
        exe += ["wfreerdp"]               # native Windows client
    return exe


# Executables we know how to smoke-test. Anything else in bin/ is shipped
# too, this list just drives validate_build.py.
KNOWN_EXECUTABLES = ("xfreerdp", "wlfreerdp", "sdl-freerdp", "wfreerdp",
                     "sfreerdp-server", "freerdp-shadow-cli", "freerdp-proxy",
                     "winpr-makecert", "winpr-hash",
                     "ffmpeg", "ffprobe", "h264enc", "h264dec", "listdevs")


# Executables we ship from the *dependency* prefix. vcpkg drops every port's
# tools into bin/ (brotli.exe, bzip2.exe, ...); only these belong in the
# package. FreeRDP's own prefix is shipped completely.
DEPS_EXECUTABLES = ("ffmpeg", "ffprobe", "h264enc", "h264dec", "listdevs")


def stage_executables(prefixes, libs_dir, deps_prefix=None, arch="host"):
    """
    Copy executables from the bin/ dirs of the given prefixes into
    pyfreerdpnative/_bin/ (Windows: into _libs/, where the DLLs are - Windows
    resolves imports from the executable's own directory) and point their
    rpath at ../_libs. Returns the list of staged paths.
    """
    # Everything - libraries and executables - goes into _libs on every
    # platform. One directory is simpler to package (the wheels just copy
    # it) and it means an executable finds its libraries next to itself,
    # so the rpath is $ORIGIN rather than $ORIGIN/../_bin.
    sysname = platform.system()
    out = libs_dir
    if not os.path.isdir(out):
        os.makedirs(out)
    staged = []
    for pfx in prefixes:
        bindir = os.path.join(pfx, "bin")
        if not os.path.isdir(bindir):
            continue
        is_deps = deps_prefix and os.path.abspath(pfx) == os.path.abspath(deps_prefix)
        for fn in sorted(os.listdir(bindir)):
            p = os.path.join(bindir, fn)
            if not os.path.isfile(p):
                continue
            if is_deps and fn.lower().split(".")[0] not in DEPS_EXECUTABLES:
                continue  # vcpkg tool noise (brotli.exe, bzip2.exe, ...)
            if sysname == "Windows":
                if not fn.lower().endswith(".exe"):
                    continue
            elif not os.access(p, os.X_OK) or fn.endswith(
                    (".so", ".dylib", ".a", ".la", ".pc")):
                continue
            dst = os.path.join(out, fn)
            shutil.copy2(p, dst)
            staged.append(dst)
            print("[bin] {0}".format(dst))
    if sysname == "Linux" and staged:
        daemon = os.path.join(prefixes[0], "libexec", "lsa4posix")
        if os.path.isfile(daemon):
            dst = os.path.join(out, "lsa4posix")
            shutil.copy2(daemon, dst)
            staged.append(dst)
        pe = _ensure_patchelf()
        for p in staged:
            try:
                subprocess.check_call([pe, "--set-rpath", "$ORIGIN", p])
            except subprocess.CalledProcessError:
                print("[bin] warning: could not set rpath on {0}".format(p))
    elif sysname == "Darwin" and staged:
        for p in staged:
            _macho_add_rpath(p, "@executable_path",
                             replace_prefix="@executable_path")
    # The executables pull in libraries the core libs don't (ffmpeg ->
    # libavformat/avfilter/avdevice, xfreerdp -> libfreerdp-client ...).
    # Walk their imports too, then make the newly copied libs relocatable.
    if staged:
        if sysname == "Windows":
            bundle_windows_runtime_deps(libs_dir, arch, deps_prefix,
                                        roots=staged)
        else:
            bundle_unix_runtime_deps(libs_dir, deps_prefix, roots=staged)
        _fix_rpath(libs_dir)
    # OpenH264's h264enc needs its config files.
    for pfx in prefixes:
        share = os.path.join(pfx, "share", "openh264")
        if os.path.isdir(share):
            dst = os.path.join(out, "openh264-config")
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            shutil.copytree(share, dst)
    print("[bin] {0} executables staged into {1} (alongside the libraries)"
          .format(len(staged), out))
    return staged


def binary_soname(path):
    """SONAME (ELF) or install-name basename (Mach-O) of a shared library."""
    try:
        if platform.system() == "Linux":
            out = subprocess.check_output(["readelf", "-d", path]).decode(
                errors="replace")
            for line in out.splitlines():
                if "(SONAME)" in line and "[" in line:
                    return line[line.index("[") + 1:line.rindex("]")]
        elif platform.system() == "Darwin":
            out = subprocess.check_output(["otool", "-D", path]).decode(
                errors="replace").splitlines()
            if len(out) >= 2 and out[1].strip():
                return os.path.basename(out[1].strip())
    except subprocess.CalledProcessError:
        pass
    return None


def soname_only(artifacts):
    """
    Keep one file per library: the SONAME (libX.so.3 / libX.3.dylib). The
    unversioned dev link and the fully versioned file are the same bytes;
    the dynamic loader resolves dependencies by SONAME and pyfreerdpnative's
    loader probes the SONAME first, so nothing else is needed. Cuts the
    minimal package to a third of its size.
    """
    sysname = platform.system()
    if sysname == "Windows":
        return artifacts
    real = {}
    for p, sub in artifacts:
        rp = os.path.realpath(p)
        real.setdefault((rp, sub), []).append(os.path.basename(p))
    keep = []
    for (rp, sub), names in real.items():
        soname = binary_soname(rp)
        if soname not in names:        # modules without version: keep as is
            soname = sorted(names, key=len)[0]
        keep.append((os.path.join(os.path.dirname(rp), soname)
                     if os.path.exists(os.path.join(os.path.dirname(rp), soname))
                     else rp, sub))
    return keep


PROXY_MODULES = ("proxy-bitmap-filter-plugin", "proxy-demo-plugin",
                 "proxy-dyn-channel-dump-plugin")


def verify_proxy_modules(out_dir, profile, host_os):
    """The proxy ships three loadable modules; make sure they were collected
    (they install to different directories per platform)."""
    if profile != "full" or not FULL_PLATFORM.get(host_os, (0, False))[1]:
        return
    found = {}
    for root, _dirs, files in os.walk(out_dir):
        for fn in files:
            for mod in PROXY_MODULES:
                if fn.startswith(mod) or fn.startswith("lib" + mod):
                    found[mod] = os.path.relpath(os.path.join(root, fn), out_dir)
    missing = [m for m in PROXY_MODULES if m not in found]
    if missing:
        raise SystemExit(
            "\nproxy modules missing from the package: {0}\n"
            "They are built with WITH_PROXY_MODULES but install to a "
            "platform-specific directory; check collect_host_artifacts()."
            .format(missing))
    print("[verify] proxy modules: {0}".format(
        ", ".join(sorted(found.values()))))


def verify_executables(staged, out_dir, profile, host_os, windows_shadow=False):
    """After staging: every executable the full profile promises is present."""
    want = expected_executables(profile, host_os, windows_shadow)
    if not want:
        return
    exts = (".exe",) if host_os == "Windows" else ("",)
    have = set()
    search = [out_dir]
    for d in (os.path.join(os.path.dirname(out_dir), "_bin"), out_dir):
        if os.path.isdir(d):
            have |= set(os.path.splitext(f)[0] for f in os.listdir(d))
    missing = [e for e in want if e not in have]
    if missing:
        raise SystemExit(
            "\nfull profile must ship these executables on {0} but they were "
            "not staged: {1}\nStaged: {2}".format(
                host_os, missing, sorted(have)))
    print("[verify] executables present: {0}".format(want))


def install_into_package(artifacts, arch="host", deps_prefix=None,
                         compact=False, krb5_libdir=None, smartcard=False):
    if compact:
        artifacts = soname_only(artifacts)
    out = os.path.join(package_root(), "pyfreerdpnative", "_libs")
    if not os.path.isdir(out):
        os.makedirs(out)
    count = 0
    module_dirs = set()
    for src_path, sub in artifacts:
        dst_dir = os.path.join(out, sub) if sub else out
        if not os.path.isdir(dst_dir):
            os.makedirs(dst_dir)
        dst = os.path.join(dst_dir, os.path.basename(src_path))
        if os.path.islink(src_path):
            target = os.path.realpath(src_path)
            shutil.copy2(target, dst)
        else:
            shutil.copy2(src_path, dst)
        if sub:
            module_dirs.add(dst_dir)
        count += 1
        print("[install] {0}".format(dst))
    print("[install] {0} libraries staged into {1}".format(count, out))
    for d in sorted(module_dirs):
        print("[install] loadable modules staged into {0}".format(d))
    if platform.system() == "Windows":
        bundle_windows_runtime_deps(out, arch, deps_prefix)
    else:
        extra_dirs = list(krb5_libdir or [])
        extra_allow = list(KRB5_RUNTIME_LIBS) if krb5_libdir else []
        if smartcard:
            dirs = smartcard_libdirs(deps_prefix, platform.system())
            stage_smartcard_modules(out, platform.system(), dirs)
            extra_dirs += dirs
            extra_allow += ["libopensc.", "libpcsclite."]
        if platform.system() == "Darwin":
            # libfreerdp3/libwinpr3 link Homebrew's OpenSSL by absolute path;
            # ship libssl/libcrypto (install names rewritten to @rpath) so
            # the package does not depend on Homebrew being installed.
            ssl_dir = os.environ.get("OPENSSL_ROOT_DIR")
            if not ssl_dir and have("brew"):
                try:
                    ssl_dir = subprocess.check_output(
                        ["brew", "--prefix", "openssl@3"],
                        stderr=subprocess.DEVNULL).decode().strip()
                except (OSError, subprocess.CalledProcessError):
                    ssl_dir = None
            if ssl_dir and os.path.isdir(os.path.join(ssl_dir, "lib")):
                extra_dirs.append(os.path.join(ssl_dir, "lib"))
                extra_allow += ["libssl.", "libcrypto."]
        bundle_unix_runtime_deps(out, deps_prefix,
                                 extra_libdirs=extra_dirs or None,
                                 extra_allow=tuple(extra_allow) or None)
        if platform.system() == "Linux":
            vendor_linux_system_libs(out)
    _fix_rpath(out)
    return out


# ---------------------------------------------------------------------------
# Linux dependency hint
# ---------------------------------------------------------------------------

LINUX_APT_DEPS = [
    "build-essential", "cmake", "ninja-build", "git", "pkg-config",
    "libssl-dev", "zlib1g-dev",
    # 3.x: WITH_KRB5 defaults ON and hard-fails without it; JSON is needed
    # for Azure AD / RDS AAD authentication (soft-disabled if missing).
    "libkrb5-dev", "libcjson-dev", "libpcsclite-dev", "opensc-pkcs11",
    "libcups2-dev", "libv4l-dev", "libusb-1.0-0-dev", "linux-libc-dev",
    "meson", "libglib2.0-dev", "libjson-glib-dev", "uuid-dev", "patchelf",
    # winpr's unicode layer needs ICU on Linux (or WITH_UNICODE_BUILTIN=ON).
    "libicu-dev",
    "libx11-dev", "libxext-dev", "libxrandr-dev", "libxinerama-dev",
    "libxfixes-dev", "libxcursor-dev", "libxi-dev", "libxv-dev",
    "libxkbfile-dev", "libxkbcommon-dev",
    "libwayland-dev", "wayland-protocols",
    "libasound2-dev",
    "libpng-dev", "libjpeg-dev",
    "libcairo2-dev",
]

LINUX_DNF_DEPS = [
    "gcc-c++", "cmake", "ninja-build", "git", "pkgconfig",
    "openssl-devel", "zlib-devel",
    "krb5-devel", "cjson-devel", "pcsc-lite-devel", "opensc", "cups-devel",
    "libusbx-devel", "kernel-headers", "glib2-devel", "json-glib-devel",
    "libuuid-devel", "meson", "patchelf",
    "libicu-devel",
    "libX11-devel", "libXext-devel", "libXrandr-devel", "libXinerama-devel",
    "libXfixes-devel", "libXcursor-devel", "libXi-devel", "libXv-devel",
    "libxkbfile-devel", "libxkbcommon-devel",
    "wayland-devel", "wayland-protocols-devel",
    "alsa-lib-devel",
    "libpng-devel", "libjpeg-turbo-devel",
    "cairo-devel",
]

# Extra packages needed only when a channel with a 'deps' tag in CHANNELS
# is enabled via --enable-channel. Keyed by that tag.
DEPS_APT = {
    "libusb": ["libusb-1.0-0-dev"],
    "cups": ["libcups2-dev"],
    "gstreamer": ["libgstreamer1.0-dev", "libgstreamer-plugins-base1.0-dev"],
    "camera": ["libv4l-dev", "libusb-1.0-0-dev"],
}

DEPS_DNF = {
    "libusb": ["libusb1-devel"],
    "cups": ["cups-devel"],
    "gstreamer": ["gstreamer1-devel", "gstreamer1-plugins-base-devel"],
    "camera": ["libv4l-devel", "libusbx-devel"],
}


def print_linux_dep_hint(profile, enable_channels=None):
    if platform.system() != "Linux":
        return
    tags = sorted(set(CHANNELS[c]["deps"] for c in _norm_set(enable_channels)
                      if c in CHANNELS and CHANNELS[c].get("deps")))
    if have("apt-get"):
        pkgs = list(LINUX_APT_DEPS)
        for t in tags:
            pkgs += DEPS_APT.get(t, [])
        print("\n[hint] On Debian/Ubuntu, the build needs roughly these packages:")
        print("    sudo apt-get install -y " + " ".join(pkgs))
    elif have("dnf"):
        pkgs = list(LINUX_DNF_DEPS)
        for t in tags:
            pkgs += DEPS_DNF.get(t, [])
        print("\n[hint] On Fedora/RHEL, the build needs roughly these packages:")
        print("    sudo dnf install -y " + " ".join(pkgs))


# ---------------------------------------------------------------------------
# Android cross-build
# ---------------------------------------------------------------------------

ANDROID_ABIS = ("arm64-v8a", "armeabi-v7a", "x86_64", "x86")


def build_android(src, abi, api_level, jobs, profile, enable_channels=None,
                  disable_channels=None, channels_enabled=True,
                  deps_prefix=None):
    if abi not in ANDROID_ABIS:
        raise SystemExit("Unknown ABI: {0}. Pick one of {1}".format(
            abi, ANDROID_ABIS))
    ndk = (os.environ.get("ANDROID_NDK_ROOT")
           or os.environ.get("ANDROID_NDK_HOME"))
    if not ndk or not os.path.isdir(ndk):
        raise SystemExit(
            "ANDROID_NDK_ROOT (or ANDROID_NDK_HOME) must point to an NDK "
            "install.")
    toolchain = os.path.join(ndk, "build", "cmake", "android.toolchain.cmake")
    if not os.path.isfile(toolchain):
        raise SystemExit(
            "NDK missing toolchain at {0}".format(toolchain))

    build_dir = os.path.join(src, "build-android-{0}".format(abi))
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    os.makedirs(build_dir)

    install_dir = os.path.join(repo_root(), "build", "android", abi)
    if not os.path.isdir(install_dir):
        os.makedirs(install_dir)

    if profile == "full":
        print("[android] Down-shifting profile 'full' -> 'minimal' (shadow "
              "server requires platform capture APIs not available via NDK). "
              "WITH_SERVER=ON is preserved.")
        profile = "minimal"

    if (api_level < 24 and channels_enabled and PROFILE_SIDES[profile][0]
            and "rdpecam" not in _norm_set(disable_channels)):
        raise SystemExit("Android Camera2 needs --api-level 24 or newer, or --disable-channel rdpecam")
    # host_os="Android" makes resolve_channels() drop the Linux-only
    # device channels (serial, parallel) - upstream does the same.
    opts = cmake_options_for(profile, host_os="Android",
                             enable_channels=enable_channels,
                             disable_channels=disable_channels,
                             channels_enabled=channels_enabled,
                             deps_prefix=deps_prefix)
    opts += json_options(deps_prefix)
    if deps_prefix:
        # The NDK toolchain restricts find_* to the sysroot.
        opts.append("-DCMAKE_FIND_ROOT_PATH={0}".format(deps_prefix))
    opts += [
        "-DWITH_X11=OFF", "-DWITH_WAYLAND=OFF",
        "-DWITH_PULSE=OFF", "-DWITH_ALSA=OFF",
        "-DWITH_KRB5=OFF",
        # No cairo in the NDK; and winpr's Android unicode backend goes
        # through JNI, which a non-Java host (Python) can't provide.
        "-DWITH_CAIRO=OFF",
        "-DWITH_UNICODE_BUILTIN=ON",
        "-DWITH_CLIENT_SDL=OFF",
        # FreeRDP turns ThinLTO on by default; with the NDK's
        # -Wl,--fatal-warnings a "loop not vectorized" remark from
        # prim_copy.c becomes a link error on i686. Not worth it.
        "-DCMAKE_INTERPROCEDURAL_OPTIMIZATION=OFF",
    ]
    # OpenSSL for Android is not in the NDK. Callers point us at a
    # cross-built copy with PYFREERDP_EXTRA_CMAKE, e.g.
    #   -DOPENSSL_ROOT_DIR=/path -DCMAKE_FIND_ROOT_PATH=/path
    # dedupe AFTER appending it so CMAKE_FIND_ROOT_PATH/CMAKE_PREFIX_PATH
    # from the deps prefix and from OpenSSL are merged, not last-wins.
    extra = os.environ.get("PYFREERDP_EXTRA_CMAKE", "").split()
    opts = dedupe_defines(opts + extra)
    extra = []

    opts = available_channel_options(src, opts)
    cfg = [
        "cmake", "-S", src, "-B", build_dir,
        "-DCMAKE_TOOLCHAIN_FILE={0}".format(toolchain),
        "-DANDROID_ABI={0}".format(abi),
        "-DANDROID_PLATFORM=android-{0}".format(api_level),
        "-DANDROID_STL=c++_shared",
        # OpenH264 is C++ and is linked in statically, so libc++ must appear
        # on the link line of the (pure C) FreeRDP libraries - otherwise lld
        # reports undefined `operator new`, `operator delete`,
        # `__cxa_pure_virtual`, `__cxa_guard_acquire` from libopenh264.a.
        # It must go through CMAKE_C_STANDARD_LIBRARIES, which CMake appends
        # to every link line: android.toolchain.cmake overwrites
        # CMAKE_SHARED_LINKER_FLAGS (the same trap documented for
        # ios.toolchain.cmake below).
        "-DCMAKE_C_STANDARD_LIBRARIES=-lc++_shared",
        "-DCMAKE_INSTALL_PREFIX={0}".format(install_dir),
    ] + opts + extra + ["-G", "Ninja"]
    require_tools(["cmake", "ninja"])
    run(cfg, env=deps_env(deps_prefix, cross=True))
    verify_selected_channels(build_dir, opts, "Android", deps_prefix)
    if deps_media_available(deps_prefix):
        verify_media_cache(build_dir, deps_prefix)
    env = deps_env(deps_prefix, cross=True)
    run(["cmake", "--build", build_dir, "--parallel", str(jobs)], env=env)
    run(["cmake", "--install", build_dir], env=env)

    target = os.path.join(package_root(), "pyfreerdpnative", "_libs", "android", abi)
    if not os.path.isdir(target):
        os.makedirs(target)
    for so in glob.glob(os.path.join(install_dir, "lib", "*.so")):
        dst = os.path.join(target, os.path.basename(so))
        shutil.copy2(so, dst)
        print("[android:{0}] {1}".format(abi, dst))
    if deps_prefix:
        # Ship the media libs the FreeRDP .so files import.
        bundle_unix_runtime_deps(target, deps_prefix)
        for so in glob.glob(os.path.join(deps_prefix, "lib", "*.so")):
            dst = os.path.join(target, os.path.basename(so))
            if not os.path.exists(dst):
                shutil.copy2(so, dst)
                print("[android] {0}".format(dst))

    # libc++_shared.so is NOT part of Android: it belongs to the NDK and must
    # travel with the libraries that use it. Without it the loader falls back
    # to whatever /system offers, which on some devices drags in a broken
    # /system/lib64/libunwind.so ("cannot locate symbol
    # XzUnpacker_Construct"). Ship the NDK's copy.
    stl = copy_android_stl(target, abi)
    if stl:
        print("[android:{0}] {1}".format(abi, stl))
    else:
        print("::warning::libc++_shared.so not found in the NDK; the package "
              "will depend on the device's copy")
    return target


# The NDK's libc++_shared.so lives under the ABI's triple.
ANDROID_STL_TRIPLES = {
    "arm64-v8a": "aarch64-linux-android",
    "armeabi-v7a": "arm-linux-androideabi",
    "x86_64": "x86_64-linux-android",
    "x86": "i686-linux-android",
    "riscv64": "riscv64-linux-android",
}


# Libraries that are OURS: they keep their names. Everything else in an
# Android _libs is a vendored dependency and gets a unique soname.
OWN_LIB_PREFIXES = ("libfreerdp", "libwinpr", "libuwac", "librdtk")
SONAME_SUFFIX = "-pyfrdp"


def uniquify_sonames(libs_dir, suffix=SONAME_SUFFIX):
    """
    Give every vendored library in `libs_dir` a unique soname and rewrite
    the DT_NEEDED entries of all libraries there to match - what auditwheel
    does for Linux wheels.

    Android's linker resolves DT_NEEDED by soname only, and a soname already
    loaded by the process wins. Termux's Python loads its own libcrypto.so
    for hashlib/ssl, so a vendored libcrypto.so with the standard soname is
    silently ignored and FreeRDP binds to the host's OpenSSL, failing on the
    first symbol the versions do not share. With libcrypto-pyfrdp.so there
    is nothing to collide with, and the aFreeRDP APK's proven shared-library
    layout can be shipped as is.

        libcrypto.so     -> libcrypto-pyfrdp.so     (file AND DT_SONAME)
        libwinpr3.so: NEEDED libcrypto.so -> NEEDED libcrypto-pyfrdp.so

    Returns the {old: new} mapping. Needs patchelf.
    """
    require_tools(["patchelf"])
    libs = sorted(f for f in os.listdir(libs_dir) if f.endswith(".so"))
    mapping = {}
    for name in libs:
        if name.startswith(OWN_LIB_PREFIXES) or suffix in name:
            continue
        mapping[name] = name[:-3] + suffix + ".so"
    if not mapping:
        print("[sonames] nothing to rename in {0}".format(libs_dir))
        return mapping
    for old, new in mapping.items():
        src, dst = os.path.join(libs_dir, old), os.path.join(libs_dir, new)
        os.rename(src, dst)
        run(["patchelf", "--set-soname", new, dst])
        print("[sonames] {0} -> {1}".format(old, new))
    for name in sorted(os.listdir(libs_dir)):
        if not name.endswith(".so"):
            continue
        path = os.path.join(libs_dir, name)
        needed = subprocess.run(["patchelf", "--print-needed", path], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE).stdout.decode().split()
        for old, new in mapping.items():
            if old in needed:
                run(["patchelf", "--replace-needed", old, new, path])
    leftovers = []
    for name in sorted(os.listdir(libs_dir)):
        if not name.endswith(".so"):
            continue
        needed = subprocess.run(["patchelf", "--print-needed", os.path.join(libs_dir, name)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().split()
        leftovers += [(name, d) for d in needed if d in mapping]
    if leftovers:
        raise SystemExit("[sonames] DT_NEEDED still references renamed libraries: {0}".format(leftovers))
    print("[sonames] {0} vendored libraries uniquified; all DT_NEEDED rewritten".format(len(mapping)))
    return mapping


def copy_android_stl(target, abi):
    """
    Copy libc++_shared.so for exactly this ABI out of the NDK into `target`.
    Returns the destination path, or None when the NDK cannot be located.
    """
    ndk = os.environ.get("ANDROID_NDK_ROOT") or os.environ.get("ANDROID_NDK_HOME")
    triple = ANDROID_STL_TRIPLES.get(abi)
    if not ndk or not triple:
        return None
    patterns = [
        os.path.join(ndk, "toolchains", "llvm", "prebuilt", "*", "sysroot",
                     "usr", "lib", triple, "libc++_shared.so"),
        os.path.join(ndk, "sources", "cxx-stl", "llvm-libc++", "libs", abi,
                     "libc++_shared.so"),
    ]
    for pattern in patterns:
        for src in sorted(glob.glob(pattern)):
            dst = os.path.join(target, "libc++_shared.so")
            shutil.copy2(src, dst)
            return dst
    return None


# ---------------------------------------------------------------------------
# iOS cross-build (host must be macOS)
# ---------------------------------------------------------------------------

IOS_PLATFORMS = ("OS64", "SIMULATOR64", "SIMULATORARM64")


def ios_media_link_options(build_dir, deps_prefix, ios_static):
    """Keep the static media dependencies usable inside iOS shared libraries."""
    if ios_static or not deps_prefix:
        return []
    opts = []
    lines = []
    if deps_has_ffmpeg(deps_prefix):
        # Both freerdp and the RDPECAM movie backend link static FFmpeg.
        # Its internal tables (e.g. ff_mpa_freq_tab) use direct arm64 page
        # relocations. If the core exports them, ld can bind the client's
        # references to another dylib instead of extracting its local copy
        # from libavcodec.a. Leave the public av* and sw* APIs alone.
        lines.append('add_link_options("LINKER:-unexported_symbol,_ff_*")')
        if deps_has(deps_prefix, "x264"):
            # FreeRDP's FindFFmpeg omits the static archive's private
            # dependencies. Link x264 into the iOS dylibs explicitly.
            archive = os.path.join(deps_prefix, "lib", "libx264.a")
            if not os.path.isfile(archive):
                raise SystemExit("Missing iOS x264 archive: " + archive)
            lines.append('link_libraries("{0}")'.format(archive))
            lines.append('add_link_options("LINKER:-unexported_symbol,_x264_*")')
    if deps_has_openh264(deps_prefix):
        # OpenH264 is C++ but FreeRDP links with the C driver. Preserve both
        # ways of supplying libc++ even when FFmpeg is also enabled.
        opts.append("-DCMAKE_C_STANDARD_LIBRARIES=-lc++")
        lines.append("link_libraries(c++)")
    if lines:
        # ios.toolchain.cmake overwrites CMAKE_SHARED_LINKER_FLAGS. Apply
        # both requirements after project() through a single include.
        hook = os.path.join(build_dir, "pyfreerdpnative-ios-media.cmake")
        with open(hook, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        opts.append("-DCMAKE_PROJECT_INCLUDE={0}".format(hook))
    return opts


def build_ios(src, jobs, profile, enable_channels=None,
              disable_channels=None, channels_enabled=True,
              ios_platform="OS64", deps_prefix=None, ios_static=False):
    if platform.system() != "Darwin":
        raise SystemExit("iOS builds require macOS + Xcode.")
    if ios_platform not in IOS_PLATFORMS:
        raise SystemExit("Unknown --ios-platform {0}; pick one of {1}".format(
            ios_platform, IOS_PLATFORMS))
    require_tools(["cmake", "xcodebuild"])
    # Prefer the toolchain FreeRDP ships (a maintained copy of
    # leetal/ios-cmake): it disables code signing for the tool binaries,
    # honours CMAKE_FIND_ROOT_PATH for cross-built deps such as OpenSSL,
    # and understands the same PLATFORM values as our thin fallback.
    toolchain = os.path.join(src, "cmake", "ios.toolchain.cmake")
    if not os.path.isfile(toolchain):
        toolchain = os.path.join(repo_root(), "cmake", "toolchains",
                                 "ios.cmake")
    if not os.path.isfile(toolchain):
        raise SystemExit("Missing iOS toolchain at {0}".format(toolchain))
    patch_source_tree(src, "iOS", profile)
    print("[ios] toolchain: {0}  platform: {1}".format(toolchain,
                                                        ios_platform))

    build_dir = os.path.join(src, "build-ios-{0}".format(ios_platform))
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    os.makedirs(build_dir)
    install_dir = os.path.join(repo_root(), "build", "ios", ios_platform)
    if not os.path.isdir(install_dir):
        os.makedirs(install_dir)

    if profile in ("full", "minimal"):
        profile = "minimal"
    opts = cmake_options_for(profile, host_os="iOS",
                             enable_channels=enable_channels,
                             disable_channels=disable_channels,
                             channels_enabled=channels_enabled,
                             deps_prefix=deps_prefix)
    opts += json_options(deps_prefix)
    if deps_prefix:
        opts += ["-DCMAKE_FIND_ROOT_PATH={0}".format(deps_prefix),
                 "-DCMAKE_FIND_ROOT_PATH_MODE_PACKAGE=BOTH",
                 "-DWITH_CAIRO=OFF"]
    opts += ios_media_link_options(build_dir, deps_prefix, ios_static)
    opts += [
        # Shared (.dylib) by default so the libraries can be embedded in an
        # app bundle as a signed framework and loaded with dlopen / ctypes -
        # the same shape FreeRDP's own client/iOS super-build uses
        # (ExternalFreeRDP.cmake imports libfreerdp3.3.dylib). --ios-static
        # gives the classic .a archives for linking straight into an app.
        "-DBUILD_SHARED_LIBS={0}".format("OFF" if ios_static else "ON"),
        "-DCMAKE_INSTALL_NAME_DIR=@rpath",
        "-DWITH_CAIRO=OFF",                 # no cairo on iOS
        "-DWITH_CLIENT_IOS=OFF",            # native iOS client is an Xcode app
        "-DWITH_CLIENT_SDL=OFF",
        "-DWITH_PLATFORM_SERVER=OFF",
        "-DWITH_SAMPLE=OFF",
        "-DWITH_KRB5=OFF",
        "-DENABLE_BITCODE=OFF",
        "-DDEPLOYMENT_TARGET=13.0",
    ]
    # Generator. Static archives don't need Xcode, and the Xcode generator
    # is the fragile part of iOS builds: multi-config output dirs
    # (Release-iphoneos/) that `cmake --install` has to resolve, code-signing
    # phases for the tool executables, and much slower builds. Prefer Ninja
    # (single-config, plain install); fall back to Xcode only if ninja is
    # missing, in which case disable code signing.
    if usable_ninja():
        generator = ["-G", "Ninja"]
    else:
        print("[ios] ninja not found; falling back to the Xcode generator")
        generator = ["-G", "Xcode"]
        opts += [
            "-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGNING_ALLOWED=NO",
            "-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGNING_REQUIRED=NO",
            "-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGN_IDENTITY=",
        ]
    # OpenSSL for iOS is not on the runner; callers hand us a cross-built
    # prefix via PYFREERDP_EXTRA_CMAKE, e.g.
    #   -DOPENSSL_ROOT_DIR=/p -DCMAKE_FIND_ROOT_PATH=/p -DCMAKE_PREFIX_PATH=/p
    # (merged with the deps prefix by dedupe_defines, see _LIST_DEFINES).
    extra = os.environ.get("PYFREERDP_EXTRA_CMAKE", "").split()
    opts = dedupe_defines(opts + extra)
    extra = []

    opts = available_channel_options(src, opts)
    cfg = [
        "cmake", "-S", src, "-B", build_dir,
        "-DCMAKE_TOOLCHAIN_FILE={0}".format(toolchain),
        "-DPLATFORM={0}".format(ios_platform),
        "-DCMAKE_INSTALL_PREFIX={0}".format(install_dir),
    ] + opts + extra + generator
    env = deps_env(deps_prefix, cross=True)
    run(cfg, env=env)
    if deps_media_available(deps_prefix):
        verify_media_cache(build_dir, deps_prefix)
    verify_selected_channels(build_dir, opts, "iOS", deps_prefix)
    run(["cmake", "--build", build_dir, "--config", "Release",
         "--parallel", str(jobs)], env=env)

    # Install is only used to get the archives into one directory. If it
    # fails (historically: Xcode generator path resolution), fall back to
    # harvesting the .a files straight from the build tree - the libraries
    # themselves were already built successfully by the step above.
    rc = run(["cmake", "--install", build_dir, "--config", "Release"],
             check=False, env=env)
    lib_exts = (".a",) if ios_static else (".dylib",)
    if rc == 0:
        archives = [q for ext in lib_exts
                    for q in glob.glob(os.path.join(install_dir, "lib", "*" + ext))]
    else:
        print("\n[ios] WARNING: cmake --install exited {0}; look for a "
              "'CMake Error' line above (it is printed before the "
              "surrounding 'Installing:' lines because cmake buffers "
              "stdout). Collecting archives from the build tree "
              "instead.".format(rc))
        archives = []
        for root, _dirs, files in os.walk(build_dir):
            for fn in files:
                if fn.endswith(lib_exts) and not fn.startswith("libfreerdp-test"):
                    archives.append(os.path.join(root, fn))
        # Only ship the public libraries (the tree also holds object
        # library archives on some generators).
        keep = ("libwinpr", "libfreerdp", "librdtk", "libfreerdp-client",
                "libfreerdp-server")
        archives = [a for a in archives
                    if os.path.basename(a).startswith(keep)]

    target = os.path.join(package_root(), "pyfreerdpnative", "_libs", "ios",
                          ios_platform)
    if not os.path.isdir(target):
        os.makedirs(target)
    staged = []
    for a in sorted(archives):
        # Follow symlinks: the versioned chain (libfreerdp3.dylib ->
        # libfreerdp3.3.dylib -> libfreerdp3.3.31.0.dylib) becomes one real
        # file per name.
        dst = os.path.join(target, os.path.basename(a))
        shutil.copy2(os.path.realpath(a), dst)
        staged.append(os.path.basename(a).lower())
        print("[ios] {0}".format(dst))
    if deps_prefix and ios_static:
        # The dependencies are static archives. In a shared build they are
        # already linked into the dylibs; only a static build needs them
        # shipped so the app can link them itself.
        for a in glob.glob(os.path.join(deps_prefix, "lib", "*.a")):
            dst = os.path.join(target, os.path.basename(a))
            shutil.copy2(a, dst)
            print("[ios] {0} (dependency)".format(dst))
    if not ios_static:
        # Each dylib finds its siblings next to itself.
        for fn in os.listdir(target):
            if fn.endswith(".dylib"):
                _macho_add_rpath(os.path.join(target, fn), "@loader_path",
                                 replace_prefix="@loader_path")
    missing = [s for s in EXPECTED_LIBS[profile]
               if not any(s in n for n in staged)]
    if missing:
        raise SystemExit("[ios] expected {0} libraries missing: {1}\n"
                         "staged: {2}".format(
                             "static" if ios_static else "shared", missing, staged))
    return target


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def check_gpl_edition(edition, prefix, out):
    """Keep the opt-in dependency prefix and staged binaries separate."""
    gpl = edition == "media-gpl"
    if gpl != deps_has(prefix, "x264"):
        raise SystemExit("x264 dependency mismatch. Use build_deps.py --edition " + edition)
    if gpl:
        for name in ("x264", "ffmpeg"):
            if not os.path.isfile(os.path.join(prefix, "share", "media-gpl", name + "-COPYING.txt")):
                raise SystemExit("Missing media-gpl license for " + name)
    if os.path.isdir(out):
        staged = os.listdir(out)
        has_gpl = any("x264" in f.lower() for f in staged)
        if has_gpl != gpl and (has_gpl or any("freerdp3" in f for f in staged)):
            raise SystemExit("Use a clean staging directory when switching media-gpl: " + out)


def stage_gpl_files(prefix, out, host_os, ios_static=False):
    """Check the dependency walk and ship the licenses alongside the binaries."""
    if host_os != "iOS" or ios_static:
        ext = {"Linux": ".so", "Android": ".so", "Windows": ".dll",
               "Darwin": ".dylib", "iOS": ".a"}[host_os]
        if not any("x264" in fn.lower() and ext in fn.lower() for fn in os.listdir(out)):
            raise SystemExit("media-gpl is missing the staged x264 library in " + out)
    for name in ("x264", "ffmpeg"):
        shutil.copy2(os.path.join(prefix, "share", "media-gpl", name + "-COPYING.txt"), out)
    shutil.copy2(os.path.join(prefix, "DEPS-MANIFEST.txt"), out)


def resolve_deps_prefix(args):
    if not args.deps_prefix:
        return None
    if args.deps_prefix != "auto":
        return os.path.abspath(args.deps_prefix)
    if args.target == "android":
        label = "android-{0}".format(args.abi)
    elif args.target == "ios":
        label = "ios-{0}".format(args.ios_platform)
    elif platform.system() == "Windows":
        label = "windows-{0}".format(host_windows_arch(args.arch))
    else:
        m = platform.machine().lower()
        m = {"amd64": "x86_64"}.get(m, m)
        label = "{0}-{1}".format(platform.system().lower(), m)
    cand = os.path.join(repo_root(), "build", "deps",
                        "{0}-{1}".format(label, args.edition))
    if os.path.isdir(cand):
        return cand
    print("[pyfreerdpnative-build] --deps-prefix auto: {0} not found".format(cand))
    return None


def verify_media_linked(out_dir, deps_prefix=None):
    """The staged libfreerdp3 must import exactly the media libs the edition
    provides, and those must be staged next to it."""
    sysname = platform.system()
    core = None
    for fn in os.listdir(out_dir):
        low = fn.lower()
        if low.startswith(("libfreerdp3", "freerdp3")) and (
                ".so" in low or low.endswith((".dylib", ".dll"))) and \
                not os.path.islink(os.path.join(out_dir, fn)):
            core = os.path.join(out_dir, fn)
            break
    if not core:
        raise SystemExit("[verify] libfreerdp3 not found in {0}".format(out_dir))
    if sysname == "Linux":
        deps = _elf_needed(core)
    elif sysname == "Darwin":
        deps = [os.path.basename(d) for d in _macho_deps(core)]
    else:
        deps = pe_imports(core)
    low = " ".join(d.lower() for d in deps)
    want = []
    if deps_has_ffmpeg(deps_prefix):
        want += ["avcodec", "swscale"]
    if deps_has_openh264(deps_prefix):
        want.append("openh264")
    missing = [n for n in want if n not in low]
    if missing:
        raise SystemExit("[verify] libfreerdp3 does not link {0}; imports: "
                         "{1}".format(missing, deps))
    present = [d for d in deps if any(n in d.lower() for n in
                                       ("av", "sw", "openh264", "usb"))]
    for d in present:
        if not os.path.exists(os.path.join(out_dir, d)):
            raise SystemExit("[verify] {0} imports {1} but it is not staged "
                             "in {2}".format(os.path.basename(core), d, out_dir))
    print("[verify] libfreerdp3 links and ships: {0}".format(
        ", ".join(sorted(present))))


# ---------------------------------------------------------------------------
# Mobile applications (aFreeRDP APK / iFreeRDP.app)
# ---------------------------------------------------------------------------
#
# Both are self-contained "super-builds": their own CMake/Gradle projects
# compile FreeRDP *and* every dependency (OpenSSL, FFmpeg, OpenH264, cJSON,
# opus, jpeg, png, webp, uriparser) from source via ExternalProject. They do
# not consume pyfreerdpnative/_libs or build/deps, so they are separate targets.

# ABIs the APK is built for. Upstream's gradle default is
# "x86;x86_64;riscv64;armeabi-v7a;arm64-v8a"; riscv64 is left out here
# because no shipping Android phone uses it and every extra ABI is a full
# native build of FreeRDP + OpenSSL + FFmpeg + OpenH264. Override with
# --apk-abis (comma or semicolon separated, "all" for upstream's list).
APK_DEFAULT_ABIS = ("armeabi-v7a", "arm64-v8a", "x86", "x86_64")
APK_ALL_ABIS = ("armeabi-v7a", "arm64-v8a", "x86", "x86_64", "riscv64")


def parse_apk_abis(value):
    if not value or value == "default":
        return list(APK_DEFAULT_ABIS)
    if value == "all":
        return list(APK_ALL_ABIS)
    abis = [a.strip() for a in value.replace(";", ",").split(",") if a.strip()]
    bad = [a for a in abis if a not in APK_ALL_ABIS]
    if bad:
        raise SystemExit("Unknown Android ABI(s) {0}; pick from {1}".format(
            bad, list(APK_ALL_ABIS)))
    return abis


def dump_android_native_logs(studio, tail=60):
    """
    On a native-build failure, print the ExternalProject stamp logs that
    actually contain the error. AGP hides them under
    <module>/.cxx/<config>/<hash>/<abi>/...-stamp/*.log.
    """
    roots = []
    for module in ("freeRDPCore", "aFreeRDP"):
        cxx = os.path.join(studio, module, ".cxx")
        if os.path.isdir(cxx):
            roots.append(cxx)
    logs = []
    for root in roots:
        for d, _dirs, files in os.walk(root):
            for fn in files:
                if fn.endswith((".log", "-err.log", "-out.log")):
                    p = os.path.join(d, fn)
                    try:
                        if os.path.getsize(p) > 0:
                            logs.append(p)
                    except OSError:
                        pass
    if not logs:
        print("[apk] no .cxx logs found to dump")
        return
    # Newest first: the failure is almost always in the last thing written.
    logs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    print("\n[apk] ==== native build logs (newest {0} of {1}) ====".format(
        min(6, len(logs)), len(logs)))
    for p in logs[:6]:
        print("\n----- {0}".format(p))
        try:
            with open(p, errors="replace") as fh:
                lines = fh.read().splitlines()
            for line in lines[-tail:]:
                print("  " + line)
        except OSError as e:
            print("  <unreadable: {0}>".format(e))


def ensure_apk_keystore(store, alias, store_pw, key_pw):
    """
    Gradle's release signing config needs a keystore. Upstream defaults to
    the literal string "~/.android/debug.keystore", which Gradle does not
    expand - it resolves inside the module directory and the build fails
    with "Keystore file ... not found". Create a self-signed one if the
    caller did not supply a real keystore.
    """
    store = os.path.abspath(os.path.expanduser(store))
    if os.path.isfile(store):
        print("[apk] signing with existing keystore {0}".format(store))
        return store
    if not have("keytool"):
        raise SystemExit("keytool not found (install a JDK) - needed to "
                         "create a signing keystore for the release APK.")
    d = os.path.dirname(store)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    print("[apk] creating a self-signed keystore at {0}\n"
          "      (fine for sideloading/CI; use --apk-keystore for a real "
          "release key)".format(store))
    run(["keytool", "-genkeypair", "-v", "-keystore", store,
         "-storepass", store_pw, "-keypass", key_pw, "-alias", alias,
         "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
         "-dname", "CN=pyfreerdpnative, OU=CI, O=pyfreerdpnative, C=US"])
    return store


def build_android_apk(src, jobs, abis=None, release_props=None,
                      build_type="Release", keystore=None,
                      key_alias="androiddebugkey", store_password="android",
                      key_password="android"):
    """
    Build the aFreeRDP APK from client/Android/Studio with Gradle.

    Needs a JDK and the Android SDK (ANDROID_HOME / ANDROID_SDK_ROOT). The
    NDK version is whatever client/Android/Studio/build.gradle asks for, so
    it is installed by the SDK manager rather than taken from our own NDK
    probe. Settings are passed through release.properties, which that
    build.gradle reads from the project directory.
    """
    studio = os.path.join(src, "client", "Android", "Studio")
    if not os.path.isdir(studio):
        raise SystemExit("client/Android/Studio missing from this FreeRDP ref")
    sdk = (os.environ.get("ANDROID_HOME")
           or os.environ.get("ANDROID_SDK_ROOT"))
    if not sdk or not os.path.isdir(sdk):
        raise SystemExit("Set ANDROID_HOME (or ANDROID_SDK_ROOT) to the "
                         "Android SDK to build the APK.")
    props = dict(release_props or {})
    props.setdefault("BUILD_UNIVERSAL", "true")   # one APK that runs anywhere
    if build_type == "Release":
        store = ensure_apk_keystore(
            keystore or os.path.join(repo_root(), "build", "android-apk",
                                     "pyfreerdpnative-release.keystore"),
            key_alias, store_password, key_password)
        props.setdefault("RELEASE_STORE_FILE", store)
        props.setdefault("RELEASE_KEY_ALIAS", key_alias)
        props.setdefault("RELEASE_STORE_PASSWORD", store_password)
        props.setdefault("RELEASE_KEY_PASSWORD", key_password)
    abis = list(abis or APK_DEFAULT_ABIS)
    props.setdefault("ABI_FILTERS", ";".join(abis))
    props.setdefault("SPLIT_ARCHITECTURES", ";".join(abis))
    print("[apk] building for {0} ABI(s): {1} (+ a universal APK)".format(
        len(abis), ", ".join(abis)))
    if props:
        path = os.path.join(studio, "release.properties")
        with open(path, "w") as fh:
            for k, v in sorted(props.items()):
                fh.write("{0}={1}\n".format(k, v))
        print("[apk] release.properties:\n  " +
              "\n  ".join("{0}={1}".format(k, v) for k, v in sorted(props.items())))

    env = dict(os.environ)
    env["ANDROID_HOME"] = sdk
    env.setdefault("ANDROID_SDK_ROOT", sdk)
    gradlew = os.path.join(studio, "gradlew")
    if os.path.isfile(gradlew):
        os.chmod(gradlew, 0o755)
        cmd = [gradlew]
    elif have("gradle"):
        cmd = ["gradle"]
    else:
        raise SystemExit("neither ./gradlew nor gradle found")
    task = "assemble{0}".format(build_type)
    gradle_args = ["--no-daemon", "--console=plain",
                   "-Dorg.gradle.jvmargs=-Xmx4g",
                   # Without this AGP prints only the tail of the native
                   # build, so a compile error inside the CMake/ninja step is
                   # invisible ("ninja: build stopped: subcommand failed").
                   "-Pandroid.native.buildOutput=verbose",
                   "--parallel", "--max-workers={0}".format(jobs), task]
    rc = run(cmd + gradle_args, cwd=studio, env=env, check=False)
    if rc != 0:
        dump_android_native_logs(studio)
        raise SystemExit("gradle {0} failed (exit {1})".format(task, rc))

    out = os.path.join(repo_root(), "build", "android-apk")
    if not os.path.isdir(out):
        os.makedirs(out)
    for fn in os.listdir(out):          # keep the keystore, drop old packages
        if fn.endswith((".apk", ".aab")):
            os.remove(os.path.join(out, fn))
    apks = []
    for root, _dirs, files in os.walk(os.path.join(studio, "aFreeRDP",
                                                   "build", "outputs")):
        for fn in files:
            if fn.endswith((".apk", ".aab")):
                dst = os.path.join(out, fn)
                shutil.copy2(os.path.join(root, fn), dst)
                apks.append(dst)
                print("[apk] {0}".format(dst))
    if not apks:
        raise SystemExit("gradle reported success but produced no .apk")
    print("[apk] {0} package(s) in {1}".format(len(apks), out))
    return out


def build_ios_app(src, jobs, ios_platform="OS64", sign=False):
    """
    Build the iFreeRDP iOS application from client/iOS.

    In FreeRDP 3.28+ this is a standalone super-build project (there is no
    WITH_CLIENT_IOS option any more): it configures FreeRDP and all its
    dependencies itself. Code signing is off by default so the build works
    on a CI runner with no provisioning profile; the resulting .app is
    unsigned and has to be signed before it can run on a device.
    """
    if platform.system() != "Darwin":
        raise SystemExit("iOS app builds require macOS + Xcode.")
    ios_src = os.path.join(src, "client", "iOS")
    if not os.path.isdir(ios_src):
        raise SystemExit("client/iOS missing from this FreeRDP ref")
    patch_source_tree(src, "iOS-app", "full")
    require_tools(["cmake", "xcodebuild"])
    build_dir = os.path.join(src, "build-ios-app-{0}".format(ios_platform))
    if os.path.exists(build_dir):
        shutil.rmtree(build_dir)
    install_dir = os.path.join(repo_root(), "build", "ios-app", ios_platform)
    if not os.path.isdir(install_dir):
        os.makedirs(install_dir)
    arch = "x86_64" if ios_platform == "SIMULATOR64" else "arm64"
    # The super-build REQUIRES a toolchain file: ExternalDeps.cmake forwards
    # it to every sub-project with
    #   get_filename_component(_toolchain_abs "${CMAKE_TOOLCHAIN_FILE}"
    #                          ABSOLUTE BASE_DIR "${CMAKE_BINARY_DIR}")
    # so configuring with CMAKE_SYSTEM_NAME=iOS instead leaves it empty and
    # that expression resolves to the *build directory*, which the
    # sub-projects then reject ("Could not find toolchain file: <build dir>").
    toolchain = os.path.join(src, "cmake", "ios.toolchain.cmake")
    if not os.path.isfile(toolchain):
        raise SystemExit("missing {0} - needed by the iOS super-build".format(
            toolchain))
    cfg = ["cmake", "-S", ios_src, "-B", build_dir, "-G", "Xcode",
           "-DCMAKE_TOOLCHAIN_FILE={0}".format(toolchain),
           "-DPLATFORM={0}".format(ios_platform),
           "-DDEPLOYMENT_TARGET=13.0",
           "-DENABLE_BITCODE=OFF",
           "-DCMAKE_INSTALL_PREFIX={0}".format(install_dir),
           "-DCMAKE_POLICY_VERSION_MINIMUM=3.5"]
    if not sign:
        cfg += ["-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGNING_ALLOWED=NO",
                "-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGNING_REQUIRED=NO",
                "-DCMAKE_XCODE_ATTRIBUTE_CODE_SIGN_IDENTITY="]
    extra = os.environ.get("PYFREERDP_EXTRA_CMAKE", "").split()
    cfg = dedupe_defines(cfg + extra)
    print("[ios-app] building iFreeRDP for {0} ({1}, {2})".format(
        ios_platform, arch, "signed" if sign else "unsigned"))
    run(cfg)
    run(["cmake", "--build", build_dir, "--config", "Release",
         "--parallel", str(jobs)])
    apps = []
    for root, dirs, _files in os.walk(build_dir):
        for d in list(dirs):
            if d.endswith(".app"):
                dst = os.path.join(install_dir, d)
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                shutil.copytree(os.path.join(root, d), dst, symlinks=True)
                apps.append(dst)
                dirs.remove(d)
    if not apps:
        raise SystemExit("the iOS build produced no .app bundle")
    for a in apps:
        print("[ios-app] {0}".format(a))
    return install_dir


def resolve_source(args):
    """
    The FreeRDP source tree to build from: --source-dir if given (validated),
    otherwise a shallow clone of --ref into the temp dir. Returns None if
    --source-dir is not a FreeRDP checkout.
    """
    if args.source_dir:
        src = os.path.abspath(args.source_dir)
        if not os.path.isfile(os.path.join(src, "CMakeLists.txt")):
            sys.stderr.write("Not a FreeRDP source tree: {0}\n".format(src))
            return None
        return src
    return fetch_source(args.ref, os.path.join(tempfile.gettempdir(),
                                               "pyfreerdpnative-build"))


def main():
    p = argparse.ArgumentParser(description="Build FreeRDP for pyfreerdpnative")
    p.add_argument("--ref", default=DEFAULT_REF, help="Git ref to build")
    p.add_argument("--prefix", default=None,
                   help="Install prefix for host builds (default: temp dir)")
    p.add_argument("--uniquify-sonames", metavar="DIR",
                   help="give the vendored libraries in DIR unique sonames and "
                        "rewrite DT_NEEDED (Android _libs); then exit")
    p.add_argument("--target",
                   choices=("host", "android", "ios", "android-apk", "ios-app"),
                   default="host")
    p.add_argument("--profile",
                   choices=("full", "client-only", "server-only", "minimal"),
                   default="full",
                   help="minimal: size-optimised libraries only (MinSizeRel, "
                        "stripped, standard edition by default). full: "
                        "feature-complete (Release, FFmpeg/OpenH264/libusb, "
                        "all channels, executables, proxy/sample; shadow "
                        "on Linux and Windows). client-only/server-only: library-only "
                        "variants of minimal. Default: full.")
    p.add_argument("--enable-channel", action="append", default=[],
                   metavar="NAME",
                   help="Turn on a default-off channel (both client and "
                        "server halves where they exist): {0}, or any "
                        "upstream CHANNEL_<NAME>. Repeatable.".format(
                            ", ".join(sorted(
                                n for n, s in CHANNELS.items()
                                if not s["default"]))))
    p.add_argument("--disable-channel", action="append", default=[],
                   metavar="NAME",
                   help="Turn off a default-on channel. Repeatable.")
    p.add_argument("--no-channels", action="store_true",
                   help="Build without any virtual channels "
                        "(WITH_CHANNELS=OFF).")
    p.add_argument("--print-version", action="store_true",
                   help="Print BUILD_SCRIPT_VERSION and exit.")
    p.add_argument("--require-version", type=int, metavar="N",
                   help="Exit 0 if this script is BUILD_SCRIPT_VERSION N, "
                        "otherwise exit 2 with an explanation (used by the "
                        "workflows to detect a stale scripts/ directory).")
    p.add_argument("--list-channels", action="store_true",
                   help="Print the channel table for the chosen profile/"
                        "target and exit without building.")
    p.add_argument("--arch", default="host",
                   choices=("host", "x64", "x86", "arm64"),
                   help="Windows only: target architecture (default: the "
                        "runner's own). x86/arm64 cross-compile with the "
                        "Visual Studio generator and the matching vcpkg "
                        "triplet.")
    p.add_argument("--apk-build-type", default="Release",
                   choices=("Release", "Debug"),
                   help="android-apk only: gradle assemble<Type>.")
    p.add_argument("--win-crt", default="auto",
                   choices=("auto", "dynamic", "static"),
                   help="Windows only, with --win-target 7/8.1: 'static' "
                        "builds DLLs that link the CRT in (no "
                        "redistributable needed, all deps must be /MT); "
                        "'dynamic' keeps vcruntime140.dll and needs "
                        "--win-toolset. Default: static unless a toolset is "
                        "given.")
    p.add_argument("--win-toolset", metavar="VXXX",
                   help="Windows only: MSVC toolset to build with, e.g. v142 "
                        "(VS 2019) or v141 (VS 2017). Needed together with "
                        "--win-target 7/8.1 to get loadable DLLs: those "
                        "toolsets' redistributables still support those "
                        "systems, whereas VS 2022's does not. Without it a "
                        "legacy target falls back to a fully static build.")
    p.add_argument("--win-target", default="10",
                   choices=tuple(sorted(WINDOWS_OS_TARGETS)),
                   help="Windows only: minimum OS to target. 10 (default) is "
                        "the tested configuration. 8.1 and 7 set "
                        "CMAKE_SYSTEM_VERSION/_WIN32_WINNT and link the CRT "
                        "statically so the binaries do not need the VC++ "
                        "redistributable (which dropped those systems at "
                        "v14.40) - both are UNTESTED and need dependencies "
                        "rebuilt with a matching toolset.")
    p.add_argument("--apk-abis", default="default", metavar="LIST",
                   help="android-apk: ABIs to build, comma separated "
                        "(default: {0}; 'all' adds riscv64). Each one is a "
                        "full native build, so the list drives the job "
                        "duration.".format(", ".join(APK_DEFAULT_ABIS)))
    p.add_argument("--apk-keystore", metavar="FILE",
                   help="android-apk: keystore for the release signing "
                        "config. A self-signed one is generated when this is "
                        "omitted (suitable for sideloading, not for Play).")
    p.add_argument("--apk-key-alias", default="androiddebugkey")
    p.add_argument("--apk-store-password", default="android")
    p.add_argument("--apk-key-password", default="android")
    p.add_argument("--ios-static", action="store_true",
                   help="iOS library target: build .a archives instead of "
                        "the default .dylib shared libraries.")
    p.add_argument("--sign-ios-app", action="store_true",
                   help="ios-app only: let Xcode code-sign the bundle "
                        "(needs a provisioning profile). Off by default so "
                        "CI can build an unsigned .app.")
    p.add_argument("--ios-platform", default="OS64", choices=IOS_PLATFORMS,
                   help="iOS only: OS64 = arm64 device (default), "
                        "SIMULATORARM64 = arm64 simulator, "
                        "SIMULATOR64 = x86_64 simulator.")
    p.add_argument("--deps-prefix", metavar="DIR",
                   help="Target prefix produced by scripts/build_deps.py. "
                        "Detects media, camera, URI and USB support and "
                        "bundles the runtime libraries into "
                        "pyfreerdpnative/_libs. 'auto' = build/deps/<label> if "
                        "it exists.")
    p.add_argument("--edition", choices=EDITIONS, default=None,
                   help="Media stack: standard (built-in codecs only), ffmpeg "
                        "(FFmpeg: H.264/MJPEG decode, AAC/Opus, swscale; no "
                        "H.264 encoder), openh264 (OpenH264 encode+decode), "
                        "media (both), media-gpl (both plus x264). Selects build/deps/<label>-<edition> "
                        "for --deps-prefix auto. Default: media for the full "
                        "profile, standard for the others.")
    p.add_argument("--with-webview", dest="webview", action="store_true",
                   default=None,
                   help="Force the webview AAD/Entra ID login helper on "
                        "(WITH_WEBVIEW_AAD_AUTH_HELPER, FreeRDP 3.33). Enabled "
                        "automatically in the full profile wherever a browser "
                        "engine exists: WebKitGTK on Linux, WKWebView on "
                        "macOS, Edge WebView2 on Windows. The webview library "
                        "is fetched at configure time (network access).")
    p.add_argument("--no-webview", dest="webview", action="store_false",
                   help="Build without the webview AAD login helper.")
    p.add_argument("--with-qt-aad", dest="qt_aad", action="store_true", default=None,
                   help="Force the Qt AAD/Entra ID login helper on "
                        "(WITH_QT_AAD_AUTH_HELPER). Enabled automatically when "
                        "Qt 6 WebEngineWidgets is found (--qt-prefix, "
                        "QT_ROOT_DIR, Qt6_DIR or a system Qt). Only the helper "
                        "is shipped; Qt WebEngine comes from the system or an "
                        "installed PySide6 / PyQt6-WebEngine at run time.")
    p.add_argument("--no-qt-aad", dest="qt_aad", action="store_false",
                   help="Build without the Qt AAD login helper.")
    p.add_argument("--qt-prefix", metavar="DIR",
                   help="Qt 6 installation (with WebEngine) for the Qt AAD helper.")
    p.add_argument("--with-windows-shadow", dest="with_windows_shadow",
                   action="store_true", default=None,
                   help="Force-build the Windows shadow server. It is already "
                        "on by default in the full profile; this only matters "
                        "to re-enable it in a script that passed "
                        "--no-windows-shadow. No effect off Windows.")
    p.add_argument("--no-windows-shadow", dest="with_windows_shadow",
                   action="store_false",
                   help="Windows only: do NOT build the shadow server "
                        "(freerdp-shadow3 / -subsystem3 / -cli). Use this if "
                        "the upstream-unmaintained DXGI subsystem fails to "
                        "compile on your toolchain.")
    p.add_argument("--with-krb5", dest="with_krb5", action="store_true",
                   default=None,
                   help="Force Kerberos on (Linux: default anyway; macOS: uses "
                        "Homebrew MIT krb5, not upstream-verified).")
    p.add_argument("--without-krb5", dest="with_krb5", action="store_false",
                   help="Build without Kerberos even where it is supported.")
    p.add_argument("--no-deps", action="store_true",
                   help="full profile only: build without FFmpeg/OpenH264/"
                        "libusb even if build/deps/<label> exists.")
    p.add_argument("--no-executables", action="store_true",
                   help="full profile only: do not build/stage executables.")
    p.add_argument("--with-executables", action="store_true",
                   help="Also build and stage the executables (xfreerdp/"
                        "wfreerdp, sfreerdp-server, freerdp-shadow-cli, "
                        "freerdp-proxy, winpr-makecert, winpr-hash, plus "
                        "ffmpeg/ffprobe/h264enc/h264dec/listdevs from the "
                        "deps prefix) into pyfreerdpnative/_bin (Windows: _libs).")
    p.add_argument("--abi", default="arm64-v8a")
    p.add_argument("--api-level", type=int, default=24)
    p.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    p.add_argument("--source-dir", default=None,
                   help="Use an existing FreeRDP checkout instead of cloning")
    p.add_argument("--skip-verify", action="store_true",
                   help="Skip post-install library verification")
    args = p.parse_args()
    if getattr(args, "uniquify_sonames", None):
        uniquify_sonames(args.uniquify_sonames)
        return

    if args.print_version:
        print(BUILD_SCRIPT_VERSION)
        return 0
    if args.require_version is not None:
        if args.require_version != BUILD_SCRIPT_VERSION:
            sys.stderr.write(
                "scripts/build_freerdp.py is version {0} but the workflow "
                "expects version {1}.\nThe repository has a stale copy of the "
                "build scripts: update scripts/build_freerdp.py, "
                "scripts/build_deps.py, scripts/validate_build.py and "
                "scripts/vcpkg.json together with the workflow files.\n".format(
                    BUILD_SCRIPT_VERSION, args.require_version))
            return 2
        print("[pyfreerdpnative-build] build script version {0} OK".format(
            BUILD_SCRIPT_VERSION))
        return 0

    print("[pyfreerdpnative-build] target={0} profile={1} ref={2} jobs={3}".format(
        args.target, args.profile, args.ref, args.jobs))
    app_target = args.target in ("android-apk", "ios-app")
    host_os = {"host": platform.system(), "android": "Android",
               "ios": "iOS", "android-apk": "Android",
               "ios-app": "iOS"}[args.target]
    if args.edition == "media-gpl" and (app_target or args.no_deps):
        p.error("media-gpl requires a native library build with dependencies")
    if args.edition == "media-gpl" and host_os == "Windows" and args.win_crt == "static":
        p.error("media-gpl requires the dynamic Windows CRT and shared codec DLLs")
    if args.edition == "media-gpl" and args.target == "ios" and args.ios_platform != "OS64":
        p.error("media-gpl supports iOS arm64 devices only")
    if app_target:
        # The mobile apps are self-contained super-builds: they compile
        # FreeRDP and every dependency themselves, so channel/edition/deps
        # resolution does not apply to them.
        src = resolve_source(args)
        if src is None:
            return 2
        if args.target == "android-apk":
            # NB: --abi is the *library* build's single-ABI switch and
            # defaults to arm64-v8a; the APK uses --apk-abis so it does not
            # silently end up single-architecture.
            patch_source_tree(src, "Android-app", "full")
            build_android_apk(src, args.jobs,
                              abis=parse_apk_abis(args.apk_abis),
                              release_props={"VERSION_NAME": args.ref},
                              build_type=args.apk_build_type,
                              keystore=args.apk_keystore,
                              key_alias=args.apk_key_alias,
                              store_password=args.apk_store_password,
                              key_password=args.apk_key_password)
        else:
            build_ios_app(src, args.jobs, ios_platform=args.ios_platform,
                          sign=args.sign_ios_app)
        return 0
    channels_enabled = not args.no_channels
    # Profile defaults: full pulls in the media deps and the executables
    # unless told otherwise; minimal never does.
    if args.edition is None:
        args.edition = "media" if args.profile == "full" else "standard"
    if args.no_deps:
        args.edition = "standard"
    needs_deps = args.edition != "standard" or (
        platform.system() == "Windows" and args.target == "host")
    if args.deps_prefix is None and (needs_deps or host_os in ("Linux", "Android", "iOS")):
        args.deps_prefix = "auto"
    if args.no_deps:
        args.deps_prefix = None
    print("[pyfreerdpnative-build] edition: {0}".format(args.edition))
    if args.profile == "full" and args.target == "host" and not args.no_executables:
        args.with_executables = True
    deps_prefix = resolve_deps_prefix(args)
    if needs_deps and args.deps_prefix and not deps_prefix \
            and not args.list_channels:
        raise SystemExit(
            "edition '{0}' needs a dependency prefix. Run "
            "scripts/build_deps.py --edition {0} first (or use "
            "--edition standard).".format(args.edition))
    stage_dir = os.path.join(package_root(), "pyfreerdpnative", "_libs")
    if args.target in ("android", "ios"):
        stage_dir = os.path.join(stage_dir, args.target,
                                 args.abi if args.target == "android" else args.ios_platform)
    if not args.list_channels:
        check_gpl_edition(args.edition, deps_prefix, stage_dir)
    if deps_prefix and args.edition != "standard":
        have_ff, have_oh = deps_has_ffmpeg(deps_prefix), deps_has_openh264(deps_prefix)
        want_ff = args.edition in ("ffmpeg", "media", "media-gpl")
        want_oh = args.edition in ("openh264", "media", "media-gpl")
        if have_ff != want_ff or have_oh != want_oh:
            raise SystemExit(
                "deps prefix {0} does not match edition {1} (has ffmpeg={2}, "
                "openh264={3})".format(deps_prefix, args.edition, have_ff, have_oh))
    if deps_prefix:
        print("[pyfreerdpnative-build] deps prefix: {0}".format(deps_prefix))
    args.enable_channel = enabled_channels(args.profile, host_os, deps_prefix,
                                           args.enable_channel, args.disable_channel)
    if args.list_channels:
        print(format_channel_table(args.profile, host_os,
                                   args.enable_channel, args.disable_channel))
        return 0
    if channels_enabled:
        rows = resolve_channels(args.profile, host_os,
                                args.enable_channel, args.disable_channel)
        print("[pyfreerdpnative-build] client channels: {0}".format(
            ", ".join(n for n, on, c, s in rows if c) or "none"))
        print("[pyfreerdpnative-build] server channels: {0}".format(
            ", ".join(n for n, on, c, s in rows if s) or "none"))
    else:
        print("[pyfreerdpnative-build] channels: disabled (--no-channels)")

    src = resolve_source(args)
    if src is None:
        return 2

    if args.edition == "media-gpl":
        _patch_x264_encoder(src)

    if args.target == "host":
        print_linux_dep_hint(args.profile, args.enable_channel)
        prefix = os.path.abspath(
            args.prefix or os.path.join(tempfile.gettempdir(),
                                        "freerdp-prefix"))
        if not os.path.isdir(prefix):
            os.makedirs(prefix)
        build_host(src, prefix, args.jobs, args.profile,
                   enable_channels=args.enable_channel,
                   disable_channels=args.disable_channel,
                   channels_enabled=channels_enabled, arch=args.arch,
                   deps_prefix=deps_prefix, executables=args.with_executables,
                   with_krb5=args.with_krb5,
                   windows_shadow=args.with_windows_shadow,
                   webview=args.webview, win_target=args.win_target,
                   win_toolset=args.win_toolset, win_crt=args.win_crt,
                   qt_aad=args.qt_aad, qt_prefix=args.qt_prefix)
        # Legacy Windows targets build DLLs again (static CRT or older
        # toolset), so the normal DLL collection applies.
        static_win = False
        artifacts = collect_host_artifacts(prefix, static=static_win)
        if not artifacts:
            sys.stderr.write(
                "No artifacts found in {0} after the build.\n"
                "Expected {1} there; a fully static Windows build installs "
                ".lib archives under lib/.\n".format(
                    prefix, "*.lib" if static_win else "shared libraries"))
            return 3
        if not args.skip_verify:
            verify_artifacts(artifacts, args.profile, host_os,
                             windows_shadow=args.with_windows_shadow,
                             static=static_win)
        out = install_into_package(
            artifacts, arch=args.arch, deps_prefix=deps_prefix,
            compact=(args.profile != "full"),
            krb5_libdir=getattr(build_host, "krb5_libdir", None),
            smartcard=channels_enabled and any(
                name == "smartcard" and client for name, on, client, server in rows))
        if args.with_executables:
            staged = stage_executables(
                [prefix] + ([deps_prefix] if deps_prefix else []),
                out, deps_prefix=deps_prefix, arch=args.arch)
            if not args.skip_verify:
                verify_executables(staged, out, args.profile, host_os,
                                   windows_shadow=args.with_windows_shadow)
                verify_proxy_modules(out, args.profile, host_os)
        # Last: after every dependency walk, so no browser engine is bundled.
        stage_aad_helpers([prefix], out, qt_prefix=args.qt_prefix)
        if static_win:
            print("\n[verify] static build: {0} .lib archive(s) staged - for "
                  "linking into your own application.\n"
                  "         They are not loadable by ctypes, so the runtime "
                  "checks are skipped.".format(len(artifacts)))
        elif not args.skip_verify:
            verify_loadable(out, args.profile, arch=args.arch)
            if deps_media_available(deps_prefix):
                verify_media_linked(out, deps_prefix)
        if args.edition == "media-gpl":
            stage_gpl_files(deps_prefix, out, host_os)
        print("\nDone. Library installed under {0}.".format(out))
        return 0

    if args.target == "android":
        build_android(src, args.abi, args.api_level, args.jobs, args.profile,
                      enable_channels=args.enable_channel,
                      disable_channels=args.disable_channel,
                      channels_enabled=channels_enabled,
                      deps_prefix=deps_prefix)
        if args.edition == "media-gpl":
            stage_gpl_files(deps_prefix, stage_dir, host_os)
        return 0

    if args.target == "ios":
        build_ios(src, args.jobs, args.profile,
                  enable_channels=args.enable_channel,
                  disable_channels=args.disable_channel,
                  channels_enabled=channels_enabled,
                  ios_platform=args.ios_platform, deps_prefix=deps_prefix,
                  ios_static=args.ios_static)
        if args.edition == "media-gpl":
            stage_gpl_files(deps_prefix, stage_dir, host_os, args.ios_static)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
