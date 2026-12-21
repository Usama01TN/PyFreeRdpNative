#!/usr/bin/env python3
"""
Validate a staged pyfreerdpnative native package: pyfreerdpnative/_libs (+ _bin).

This is the executable specification of "the build works". It is run by
CI on every native platform after scripts/build_freerdp.py, and can be run
locally the same way:

    python scripts/validate_build.py                # libraries only
    python scripts/validate_build.py --media        # + FFmpeg/OpenH264/libusb
    python scripts/validate_build.py --media --executables --loopback

Checks (each is a named test; failures are collected, not fatal on first):

  libs        every core library loads cold via ctypes by absolute path,
              in a fresh interpreter, with LD_LIBRARY_PATH scrubbed.
  channels    server channel entry points are exported from
              libfreerdp-server3; client channel entries are present in
              libfreerdp-client3 (nm on ELF/Mach-O, ctypes on Windows).
  media       libfreerdp3 imports avcodec/swscale/openh264 and those files
              are staged; h264_context_new() returns a context (so FreeRDP
              found a working H.264 backend); freerdp_dsp_supports_format()
              says yes for AAC/MP3/GSM/ADPCM (DSP FFmpeg backend active).
  ffmpeg      ffmpeg encodes a test pattern with libopenh264 to Annex-B
              H.264; ffprobe identifies it; ffmpeg decodes it back and the
              frame count matches. Same round trip for AAC audio.
  openh264    h264dec decodes the stream produced above to raw YUV of the
              expected size; WelsGetCodecVersion() via ctypes.
  libusb      libusb_init/get_device_list/exit via ctypes (works with zero
              devices); `listdevs` runs.
  executables every staged executable has all dynamic deps resolvable and
              answers --version / --help; winpr-makecert produces a cert.
  loopback    (Linux, opt-in) sfreerdp-server + xfreerdp under xvfb-run:
              the server must log "is activated" and "RDPSND Activated"
              (i.e. TLS handshake, capability exchange, static channel
              negotiation all succeeded end to end).

Exit status is non-zero if any selected check fails. Style: Py2-compatible
syntax, runs on Python 3.
"""

from __future__ import print_function

import argparse
import ctypes
import glob
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time

SYS = platform.system()
EXT = {"Windows": ".dll", "Darwin": ".dylib"}.get(SYS, ".so")

# Must match BUILD_SCRIPT_VERSION in build_freerdp.py (workflow handshake).
BUILD_SCRIPT_VERSION = 47


RESULTS = []


def ok(name, detail=""):
    RESULTS.append((name, True, detail))
    print("[PASS] {0}{1}".format(name, (" - " + detail) if detail else ""))


def fail(name, detail):
    RESULTS.append((name, False, detail))
    print("[FAIL] {0} - {1}".format(name, detail))


def skip(name, detail):
    print("[SKIP] {0} - {1}".format(name, detail))


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_lib(libs, stem):
    hits = sorted(p for p in glob.glob(os.path.join(libs, "*" + stem + "*"))
                  if EXT in os.path.basename(p) and os.path.isfile(p)
                  and not os.path.basename(p).endswith((".a", ".lib")))
    # Prefer the SONAME-less / most generic name so the same path works on
    # every platform; ctypes follows to the real file anyway.
    return hits[0] if hits else None


def find_exe(bins, name):
    for d in bins:
        for cand in (name, name + ".exe"):
            p = os.path.join(d, cand)
            if os.path.isfile(p):
                return p
    return None


def run(cmd, timeout=120, env=None, cwd=None, input_data=None):
    """
    Run a command, capture combined output, enforce a timeout. On POSIX the
    child gets its own process group so a timeout kills wrappers *and* their
    children (xvfb-run -> Xvfb + xfreerdp); otherwise the grandchildren keep
    the pipe open and communicate() never returns.
    """
    kw = {}
    if SYS != "Windows":
        kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, env=env, cwd=cwd,
                            stdin=subprocess.PIPE if input_data else None, **kw)
    try:
        out, _ = proc.communicate(input_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        if SYS != "Windows":
            import signal
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                time.sleep(1)
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        else:
            proc.kill()
        out, _ = proc.communicate()
        return 124, out.decode(errors="replace")
    return proc.returncode, out.decode(errors="replace")


def exe_env(libs):
    """PATH/LD_LIBRARY_PATH so executables can be started from anywhere."""
    env = dict(os.environ)
    if SYS == "Windows":
        env["PATH"] = libs + os.pathsep + env.get("PATH", "")
    # On Linux/macOS the executables carry an rpath to ../_libs, so no
    # library path is set on purpose: that is part of what we validate.
    return env


# ---------------------------------------------------------------------------
# libs
# ---------------------------------------------------------------------------

COLD_LOAD = r'''
import ctypes, os, sys
libs, paths = sys.argv[1], sys.argv[2:]
if sys.platform == "win32":
    os.add_dll_directory(libs)
for p in paths:
    try:
        ctypes.CDLL(p)
    except OSError as e:
        sys.exit("%s: %s" % (os.path.basename(p), e))
print("ok")
'''


def check_libs(libs, want):
    paths = []
    for stem in want:
        p = find_lib(libs, stem)
        if not p:
            fail("libs", "no file for {0} in {1}".format(stem, libs))
            return None
        paths.append(p)
    env = dict(os.environ)
    for k in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
              "DYLD_FALLBACK_LIBRARY_PATH"):
        env.pop(k, None)
    rc, out = run([sys.executable, "-c", COLD_LOAD, libs] + paths, env=env)
    if rc != 0:
        fail("libs", out.strip())
        return None
    ok("libs", "{0} libraries load cold".format(len(paths)))
    return dict(zip(want, paths))


# ---------------------------------------------------------------------------
# channels
# ---------------------------------------------------------------------------

SERVER_CHANNEL_SYMS = ["cliprdr_server_context_new", "rdpsnd_server_context_new",
                       "audin_server_context_new", "rdpgfx_server_context_new",
                       "disp_server_context_new", "rail_server_context_new",
                       "rdpei_server_context_new", "drdynvc_server_context_new",
                       "rdpdr_server_context_new", "echo_server_context_new",
                       "encomsp_server_context_new", "remdesk_server_context_new",
                       "ainput_server_context_new", "location_server_context_new",
                       "mouse_cursor_server_context_new", "camera_device_server_context_new"]

# name -> FREERDP_ADDIN_CHANNEL_* flags used to resolve it from the client's
# static addin table (include/freerdp/addin.h).
ADDIN_STATIC, ADDIN_DYNAMIC, ADDIN_DEVICE, ADDIN_ENTRYEX = (
    0x1000, 0x2000, 0x4000, 0x8000)
CLIENT_CHANNELS = {
    "cliprdr": ADDIN_STATIC | ADDIN_ENTRYEX, "rdpsnd": ADDIN_STATIC | ADDIN_ENTRYEX,
    "drdynvc": ADDIN_STATIC | ADDIN_ENTRYEX, "rail": ADDIN_STATIC | ADDIN_ENTRYEX,
    "rdpdr": ADDIN_STATIC | ADDIN_ENTRYEX, "encomsp": ADDIN_STATIC | ADDIN_ENTRYEX,
    "remdesk": ADDIN_STATIC | ADDIN_ENTRYEX,
    "rdpgfx": ADDIN_DYNAMIC, "disp": ADDIN_DYNAMIC, "audin": ADDIN_DYNAMIC,
    "rdpei": ADDIN_DYNAMIC, "echo": ADDIN_DYNAMIC, "ainput": ADDIN_DYNAMIC,
    "location": ADDIN_DYNAMIC, "video": ADDIN_DYNAMIC, "geometry": ADDIN_DYNAMIC,
    "drive": ADDIN_DEVICE, "smartcard": ADDIN_DEVICE, "printer": ADDIN_DEVICE,
    "rdpeci": ADDIN_DYNAMIC, "rdpemsc": ADDIN_DYNAMIC,
}
CLIENT_CHANNELS_FULL_ONLY = {"urbdrc": ADDIN_DYNAMIC}


def load_all(paths):
    """ctypes-load winpr -> freerdp -> client/server, RTLD_GLOBAL, in order."""
    if SYS == "Windows":
        os.add_dll_directory(os.path.dirname(list(paths.values())[0]))
    libs = {}
    for stem in ("winpr3", "freerdp3", "freerdp-client3", "freerdp-server3"):
        if stem in paths:
            libs[stem] = ctypes.CDLL(paths[stem], mode=getattr(
                ctypes, "RTLD_GLOBAL", 0))
    return libs


def check_channels(paths, media=False, edition="standard", require_modules=False):
    libs = load_all(paths)
    srv = libs.get("freerdp-server3")
    cli = libs.get("freerdp-client3")
    if srv:
        # Server channel contexts are exported (FREERDP_API) - survive strip.
        missing = [s for s in SERVER_CHANNEL_SYMS if not hasattr(srv, s)]
        if missing:
            fail("channels.server", "missing {0}".format(missing))
        else:
            ok("channels.server", "{0} server channels exported".format(
                len(SERVER_CHANNEL_SYMS)))
    if cli:
        # Client channels live in a hidden static table; ask FreeRDP's own
        # resolver for each one (works on stripped binaries, all platforms).
        try:
            fn = cli.freerdp_channels_load_static_addin_entry
        except AttributeError:
            fail("channels.client", "freerdp_channels_load_static_addin_entry "
                                    "not exported")
            return libs
        fn.restype = ctypes.c_void_p
        fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                       ctypes.c_uint32]
        want = dict(CLIENT_CHANNELS)
        if media:
            want.update(CLIENT_CHANNELS_FULL_ONLY)
        if SYS != "Windows":
            want["rdaccess"] = ADDIN_DYNAMIC
        subsystems = [("printer", "win" if SYS == "Windows" else "cups")]
        if SYS == "Darwin":
            subsystems.append(("rdpecam", "avfoundation"))
        if SYS == "Linux" and require_modules:
            subsystems += [("rdpecam", "v4l"), ("audin", "oss"), ("rdpsnd", "oss")]
        if edition in ("ffmpeg", "media", "media-gpl"):
            subsystems.append(("rdpecam", "movie"))
        if any(n == "rdpecam" for n, sub in subsystems):
            want["rdpecam"] = ADDIN_DYNAMIC
        missing = [n for n, flags in sorted(want.items())
                   if not fn(n.encode(), None, None, flags)]
        for name, sub in subsystems:
            if not fn(name.encode(), sub.encode(), None, want[name]):
                missing.append(name + "/" + sub)
        if missing:
            fail("channels.client", "not in static addin table: {0}".format(missing))
        else:
            ok("channels.client", "{0} client channels resolve from the static "
                                  "addin table".format(len(want)))
        if not missing:
            ok("channels.backends", ", ".join(name + "/" + sub for name, sub in subsystems))
    return libs


def check_modules(libs, paths):
    """Check the packaged dependencies, including modules loaded through dlopen."""
    files = os.listdir(libs)
    if SYS == "Linux":
        expected = ["libkrb5.so.", "liburiparser.so.", "libsso-mib.so.", "libcups.so.",
                    "libpcsclite.so.1", "opensc-pkcs11.so", "libusb-1.0.so."]
    elif SYS == "Darwin":
        expected = ["libkrb5.", "liburiparser.", "opensc-pkcs11.so"]
    else:
        expected = ["uriparser", "liburiparser"]
        if any(f.lower().startswith(tuple(expected)) and f.endswith(".dll") for f in files):
            ok("modules", "uriparser DLL")
        else:
            fail("modules", "missing uriparser DLL")
        return
    missing = [stem for stem in expected if not any(f.startswith(stem) for f in files)]
    if missing:
        fail("modules", "not staged: {0}".format(missing))
        return
    try:
        module = ctypes.CDLL(os.path.join(libs, "opensc-pkcs11.so"))
        _ = module.C_GetFunctionList
        if SYS == "Linux":
            pcsc = ctypes.CDLL(os.path.join(libs, "libpcsclite.so.1"))
            _ = pcsc.SCardEstablishContext
        imports = [os.path.basename(d) for path in paths.values() for d in dyn_deps(path)]
        linked = ["liburiparser.", "libkrb5."]
        if SYS == "Linux":
            linked += ["libsso-mib.", "libcups."]
        missing = [stem for stem in linked if not any(name.startswith(stem) for name in imports)]
        if missing:
            fail("modules", "not linked: {0}".format(missing))
        else:
            ok("modules", "Kerberos, URI, printing and smart-card libraries staged")
    except (OSError, AttributeError) as exc:
        fail("modules", str(exc))


# ---------------------------------------------------------------------------
# Kerberos (SSPI security packages)
# ---------------------------------------------------------------------------

SEC_E_UNSUPPORTED_FUNCTION = 0x80090302


def check_kerberos(paths, expect):
    """
    Exercise winpr's SSPI at runtime: enumerate the security packages and
    try to acquire a Kerberos credential handle with no identity. A build
    with krb5 goes into libkrb5 (ccache lookup) and comes back with e.g.
    SEC_E_NO_CREDENTIALS - instantly, no network. A build without returns
    SEC_E_UNSUPPORTED_FUNCTION. On Windows winpr forwards to the native
    SSPI, so Kerberos is provided by the OS.

    expect: True (must be live), False (must be compiled out), None (report).
    """
    winpr = paths.get("winpr3")
    if not winpr:
        return
    # SEC_ENTRY is __stdcall on Windows (the SDK's sspi.h). On x64 that is
    # indistinguishable from cdecl, but on 32-bit x86 the export is name-
    # decorated (_InitSecurityInterfaceExA@4) and every function-table
    # pointer must be called with the stdcall convention.
    if SYS == "Windows":
        os.add_dll_directory(os.path.dirname(winpr))
        lib = ctypes.WinDLL(winpr)
        FN = ctypes.WINFUNCTYPE
    else:
        lib = ctypes.CDLL(winpr)
        FN = ctypes.CFUNCTYPE

    class SecHandle(ctypes.Structure):
        _fields_ = [("dwLower", ctypes.c_void_p), ("dwUpper", ctypes.c_void_p)]

    class TimeStamp(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]

    class SecPkgInfoA(ctypes.Structure):
        _fields_ = [("fCapabilities", ctypes.c_uint32), ("wVersion", ctypes.c_uint16),
                    ("wRPCID", ctypes.c_uint16), ("cbMaxToken", ctypes.c_uint32),
                    ("Name", ctypes.c_char_p), ("Comment", ctypes.c_char_p)]
    ENUM = FN(ctypes.c_int32, ctypes.POINTER(ctypes.c_uint32),
              ctypes.POINTER(ctypes.POINTER(SecPkgInfoA)))
    ACQ = FN(ctypes.c_int32, ctypes.c_char_p, ctypes.c_char_p,
             ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p,
             ctypes.c_void_p, ctypes.c_void_p,
             ctypes.POINTER(SecHandle), ctypes.POINTER(TimeStamp))
    FREE = FN(ctypes.c_int32, ctypes.POINTER(SecHandle))

    class Table(ctypes.Structure):
        _fields_ = [("dwVersion", ctypes.c_uint32),
                    ("EnumerateSecurityPackagesA", ENUM),
                    ("QueryCredentialsAttributesA", ctypes.c_void_p),
                    ("AcquireCredentialsHandleA", ACQ),
                    ("FreeCredentialsHandle", FREE)]
    init = None
    for name in ("InitSecurityInterfaceExA", "_InitSecurityInterfaceExA@4"):
        try:
            init = getattr(lib, name)
            break
        except AttributeError:
            continue
    if init is None:
        fail("kerberos", "InitSecurityInterfaceExA not exported by winpr "
                         "(tried undecorated and stdcall-decorated names)")
        return
    init.restype = ctypes.POINTER(Table)
    init.argtypes = [ctypes.c_uint32]
    table = init(0).contents
    n = ctypes.c_uint32()
    arr = ctypes.POINTER(SecPkgInfoA)()
    if table.EnumerateSecurityPackagesA(ctypes.byref(n), ctypes.byref(arr)) != 0:
        fail("kerberos", "EnumerateSecurityPackagesA failed")
        return
    names = [arr[i].Name.decode(errors="replace") for i in range(n.value)]
    if "Kerberos" not in names:
        fail("kerberos", "Kerberos not among SSPI packages: {0}".format(names))
        return
    cred = SecHandle()
    ts = TimeStamp()
    status = table.AcquireCredentialsHandleA(None, b"Kerberos", 2, None, None,
                                             None, None, ctypes.byref(cred),
                                             ctypes.byref(ts)) & 0xFFFFFFFF
    if status == 0:
        table.FreeCredentialsHandle(ctypes.byref(cred))
    live = status != SEC_E_UNSUPPORTED_FUNCTION
    detail = "packages {0}; Kerberos AcquireCredentialsHandle -> 0x{1:08X} ({2})".format(
        names, status, "krb5 backend live" if live else "compiled out")
    if SYS == "Windows":
        detail = "native SSPI; " + detail
    if expect is True and not live:
        fail("kerberos", detail)
    elif expect is False and live:
        fail("kerberos", "expected no Kerberos but " + detail)
    else:
        ok("kerberos", detail)


# ---------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------

def dyn_deps(path):
    if SYS == "Linux":
        out = subprocess.check_output(["readelf", "-d", path]).decode(
            errors="replace")
        return [l[l.index("[") + 1:l.rindex("]")] for l in out.splitlines()
                if "(NEEDED)" in l]
    if SYS == "Darwin":
        out = subprocess.check_output(["otool", "-L", path]).decode(
            errors="replace")
        return [l.strip().split(" (")[0] for l in out.splitlines()[1:]
                if l.strip()]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import build_freerdp
    return build_freerdp.pe_imports(path)


class AUDIO_FORMAT(ctypes.Structure):
    _fields_ = [("wFormatTag", ctypes.c_uint16), ("nChannels", ctypes.c_uint16),
                ("nSamplesPerSec", ctypes.c_uint32),
                ("nAvgBytesPerSec", ctypes.c_uint32),
                ("nBlockAlign", ctypes.c_uint16),
                ("wBitsPerSample", ctypes.c_uint16),
                ("cbSize", ctypes.c_uint16), ("data", ctypes.c_void_p)]


# WAVE_FORMAT_* tags FreeRDP routes to the FFmpeg DSP backend. (GSM610,
# MS-ADPCM, G.723.1, A-law/u-law are filtered out of that backend by FreeRDP
# itself unless WITH_DSP_EXPERIMENTAL, and are served by FreeRDP's built-in
# codecs instead, so they are not evidence either way.)
DSP_FORMATS = {"AAC": (0xA106, 2, 44100, 16), "Opus": (0x704F, 2, 48000, 16),
               "PCM": (0x0001, 2, 44100, 16)}


def check_x264_encoder(core):
    """Exercise the RDP compressor itself, including builds without the CLI."""
    ptr, uint = ctypes.c_void_p, ctypes.c_uint32
    core.h264_context_new.argtypes = [ctypes.c_int]
    core.h264_context_new.restype = ptr
    core.h264_context_free.argtypes = [ptr]
    core.h264_context_free.restype = None
    core.h264_context_reset.argtypes = [ptr, uint, uint]
    core.h264_get_yuv_buffer.argtypes = [ptr, uint, uint, uint, ctypes.POINTER(ptr),
                                         ctypes.POINTER(uint)]
    core.h264_compress.argtypes = [ptr, ctypes.POINTER(ptr), ctypes.POINTER(uint)]
    ctx = core.h264_context_new(1)
    try:
        if not ctx or not core.h264_context_reset(ctx, 64, 64):
            fail("media.x264", "could not initialise H.264 compression")
            return
        planes, strides = (ptr * 3)(), (uint * 3)()
        if core.h264_get_yuv_buffer(ctx, 64, 64, 64, planes, strides) < 0:
            fail("media.x264", "could not allocate a YUV420 frame")
            return
        for i, rows in enumerate((64, 32, 32)):
            ctypes.memset(planes[i], 128, rows * strides[i])
        data, size = ptr(), uint()
        rc = core.h264_compress(ctx, ctypes.byref(data), ctypes.byref(size))
        # x264 identifies itself in the first frame's unregistered SEI.
        if rc <= 0 or not data.value or b"x264 - core" not in ctypes.string_at(data, size.value):
            fail("media.x264", "FreeRDP did not return an x264-encoded keyframe")
            return
        ok("media.x264", "FreeRDP compressed a 64x64 frame with x264")
    finally:
        if ctx:
            core.h264_context_free(ctx)


def expected_h264_encoder(system, ffmpeg, openh264, deps):
    """
    Whether h264_context_new(compressor=1) must succeed. FFmpeg alone has no
    H.264 *encoder* in an LGPL build, so it comes from OpenH264 or the OS:
    Media Foundation on Windows (FFmpeg's h264_mf), and - FreeRDP 3.33+ -
    Apple VideoToolbox on macOS, whenever libfreerdp3 links its framework.
    """
    videotoolbox = system == "Darwin" and any("VideoToolbox.framework" in d for d in deps)
    return bool(openh264 or (system == "Windows" and ffmpeg) or videotoolbox)


def check_media(libs, paths, edition="media"):
    ffmpeg = edition in ("ffmpeg", "media", "media-gpl")
    openh264 = edition in ("openh264", "media", "media-gpl")
    core = paths.get("freerdp3")
    deps = dyn_deps(core)
    low = " ".join(os.path.basename(d).lower() for d in deps)
    want = (["avcodec", "swscale"] if ffmpeg else []) + (["openh264"] if openh264 else [])
    forbid = ([] if ffmpeg else ["avcodec"]) + ([] if openh264 else ["openh264"])
    missing = [n for n in want if n not in low]
    present_forbidden = [n for n in forbid if n in low]
    if missing or present_forbidden:
        fail("media.linked", "edition {0}: libfreerdp3 missing {1}, unexpectedly "
             "links {2}; imports: {3}".format(edition, missing, present_forbidden, deps))
        return
    for d in deps:
        b = os.path.basename(d)
        if any(n in b.lower() for n in ("avcodec", "avutil", "swscale",
                                        "swresample", "openh264", "usb-1.0")):
            if not os.path.exists(os.path.join(libs, b)):
                fail("media.staged", "{0} imported but not in {1}".format(b, libs))
                return
    ok("media.linked", "edition {0}: libfreerdp3 imports {1} and they are staged".format(
        edition, ", ".join(want)))

    if SYS == "Windows":
        os.add_dll_directory(libs)
    lib = ctypes.CDLL(core)
    try:
        lib.h264_context_new.restype = ctypes.c_void_p
        lib.h264_context_new.argtypes = [ctypes.c_int]
        lib.h264_context_free.argtypes = [ctypes.c_void_p]
    except AttributeError as e:
        fail("media.h264", "symbol missing: {0}".format(e))
        return
    results = []
    for compressor in (0, 1):
        ctx = lib.h264_context_new(compressor)
        results.append(bool(ctx))
        if ctx:
            lib.h264_context_free(ctx)
    expect_enc = expected_h264_encoder(SYS, ffmpeg, openh264, deps)
    if results[0] and (results[1] == expect_enc or (SYS == "Windows" and results[1])):
        ok("media.h264", "h264_context_new(): decoder yes, encoder {0} - as "
                         "expected for edition {1}".format(
                             "yes" if results[1] else "no", edition))
    else:
        fail("media.h264", "h264_context_new decoder={0} encoder={1}; expected "
                           "decoder=True encoder={2} for edition {3}".format(
                               results[0], results[1], expect_enc, edition))
    if edition == "media-gpl":
        check_x264_encoder(lib)
    if not ffmpeg:
        return  # DSP FFmpeg backend is absent by design in openh264 edition

    try:
        lib.freerdp_dsp_supports_format.restype = ctypes.c_int
        lib.freerdp_dsp_supports_format.argtypes = [ctypes.POINTER(AUDIO_FORMAT),
                                                    ctypes.c_int]
    except AttributeError as e:
        fail("media.dsp", "symbol missing: {0}".format(e))
        return
    unsupported = []
    for name, (tag, ch, rate, bits) in DSP_FORMATS.items():
        # 3.35 validates nBlockAlign before checking any codec.
        align = ch * bits // 8 if tag == 1 else 1
        f = AUDIO_FORMAT(tag, ch, rate, rate * align if tag == 1 else 0, align, bits, 0, None)
        if not lib.freerdp_dsp_supports_format(ctypes.byref(f), 0):
            unsupported.append(name)
    if unsupported:
        fail("media.dsp", "decoder does not support {0} - DSP FFmpeg backend "
                          "not active".format(unsupported))
    else:
        ok("media.dsp", "DSP backend decodes {0}".format(
            ", ".join(sorted(DSP_FORMATS))))


# ---------------------------------------------------------------------------
# ffmpeg / openh264 / libusb
# ---------------------------------------------------------------------------

def check_ffmpeg_libs(libs, edition):
    """Library-level FFmpeg check (all profiles): the staged libavcodec loads
    and knows the decoders FreeRDP relies on."""
    path = find_lib(libs, "avcodec")
    if not path:
        fail("ffmpeg.lib", "libavcodec not staged in {0}".format(libs))
        return
    if SYS == "Windows":
        os.add_dll_directory(libs)
    lib = ctypes.CDLL(path)
    lib.avcodec_version.restype = ctypes.c_uint
    v = lib.avcodec_version()
    lib.avcodec_find_decoder_by_name.restype = ctypes.c_void_p
    lib.avcodec_find_decoder_by_name.argtypes = [ctypes.c_char_p]
    lib.avcodec_find_encoder_by_name.restype = ctypes.c_void_p
    lib.avcodec_find_encoder_by_name.argtypes = [ctypes.c_char_p]
    missing = [n for n in ("h264", "mjpeg", "aac", "opus")
               if not lib.avcodec_find_decoder_by_name(n.encode())]
    if missing:
        fail("ffmpeg.lib", "libavcodec {0}.{1}.{2} lacks decoders {3}".format(
            v >> 16, (v >> 8) & 0xFF, v & 0xFF, missing))
        return
    enc = bool(lib.avcodec_find_encoder_by_name(b"libopenh264"))
    if enc != (edition in ("media", "media-gpl")):
        fail("ffmpeg.lib", "libopenh264 encoder {0} but edition is {1}".format(
            "present" if enc else "absent", edition))
        return
    x264 = bool(lib.avcodec_find_encoder_by_name(b"libx264"))
    if x264 != (edition == "media-gpl"):
        fail("ffmpeg.lib", "unexpected libx264 availability for " + edition)
        return
    if x264:
        imports = [os.path.basename(dep) for dep in dyn_deps(path)
                   if "x264" in os.path.basename(dep).lower()]
        if not imports or not all(os.path.isfile(os.path.join(libs, d)) for d in imports):
            fail("ffmpeg.x264", "libavcodec must import the packaged x264 library")
            return
        ok("ffmpeg.x264", "libx264 encoder registered and dependency staged")
    ok("ffmpeg.lib", "libavcodec {0}.{1}.{2}: h264/mjpeg/aac/opus decoders, "
                     "libopenh264 encoder {3}".format(
                         v >> 16, (v >> 8) & 0xFF, v & 0xFF,
                         "present" if enc else "absent (as expected)"))


def synth_video(tmp, w=320, h=240, n=25):
    """Raw YUV420 test clip generated in Python (no lavfi/testsrc needed)."""
    yuv = os.path.join(tmp, "src.yuv")
    with open(yuv, "wb") as fh:
        for i in range(n):
            fh.write(bytes(((x + y + 3 * i) & 0xFF) for y in range(h) for x in range(w)))
            fh.write(bytes([128 + (i % 16)]) * (w * h // 4))
            fh.write(bytes([128 - (i % 16)]) * (w * h // 4))
    return ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "{0}x{1}".format(w, h),
            "-r", "25", "-i", yuv]


def synth_audio(tmp, rate=44100, seconds=1):
    """Raw 16-bit mono sine generated in Python (no lavfi/sine needed)."""
    import math
    import struct
    pcm = os.path.join(tmp, "src.pcm")
    with open(pcm, "wb") as fh:
        for i in range(rate * seconds):
            fh.write(struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440 * i / rate))))
    return ["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", pcm]


def check_ffmpeg(bins, libs, tmp, with_openh264=True, executables=True, with_x264=False):
    ffmpeg = find_exe(bins, "ffmpeg")
    ffprobe = find_exe(bins, "ffprobe")
    if not executables:
        skip("ffmpeg.exe", "profile ships no executables; library checks only")
        return None
    if not ffmpeg or not ffprobe:
        fail("ffmpeg", "ffmpeg/ffprobe executables not staged")
        return None
    env = exe_env(libs)
    rc, out = run([ffmpeg, "-hide_banner", "-version"], env=env)
    if rc != 0 or "libavcodec" not in out:
        fail("ffmpeg.version", out.strip()[-800:])
        return None
    ok("ffmpeg.version", out.splitlines()[0])

    h264 = None
    if with_openh264 or with_x264:
        encoder = "libx264" if with_x264 else "libopenh264"
        h264 = os.path.join(tmp, "test.h264")
        rc, out = run([ffmpeg, "-hide_banner", "-y"] + synth_video(tmp) +
                      ["-frames:v", "25", "-c:v", encoder, "-f", "h264", h264],
                      env=env)
        if rc != 0 or not os.path.getsize(h264):
            fail("ffmpeg.encode_" + encoder, out.strip()[-1200:])
            return None
        rc, out = run([ffprobe, "-v", "error", "-count_frames", "-show_entries",
                       "stream=codec_name,nb_read_frames", "-of", "csv=p=0", h264],
                      env=env)
        if rc != 0 or "h264" not in out or ",25" not in out.replace("\n", ""):
            fail("ffmpeg.decode_h264", "ffprobe: {0}".format(out.strip()))
            return None
        ok("ffmpeg.h264_roundtrip", "25 frames encoded with {0}, decoded "
                                    "with FFmpeg h264".format(encoder))
    else:
        # No H.264 encoder in the LGPL-only build: prove the video path with
        # MJPEG (the camera channel's format) and confirm h264 decoding is
        # compiled in.
        mjpg = os.path.join(tmp, "test.mjpeg")
        rc, out = run([ffmpeg, "-hide_banner", "-y"] + synth_video(tmp) +
                      ["-frames:v", "25", "-pix_fmt", "yuvj420p", "-c:v", "mjpeg",
                       "-f", "mjpeg", mjpg], env=env)
        if rc != 0:
            fail("ffmpeg.encode_mjpeg", out.strip()[-800:])
            return None
        rc, out = run([ffprobe, "-v", "error", "-count_frames", "-show_entries",
                       "stream=codec_name,nb_read_frames", "-of", "csv=p=0", mjpg],
                      env=env)
        if rc != 0 or "mjpeg" not in out or ",25" not in out.replace("\n", ""):
            fail("ffmpeg.decode_mjpeg", "ffprobe: {0}".format(out.strip()))
            return None
        rc, out = run([ffmpeg, "-hide_banner", "-decoders"], env=env)
        if " h264 " not in out:
            fail("ffmpeg.h264_decoder", "h264 decoder not compiled in")
            return None
        ok("ffmpeg.mjpeg_roundtrip", "25 MJPEG frames round-tripped; h264 decoder present")

    aac = os.path.join(tmp, "test.adts")
    rc, out = run([ffmpeg, "-hide_banner", "-y"] + synth_audio(tmp) +
                  ["-c:a", "aac", "-b:a", "96k", "-f", "adts", aac], env=env)
    if rc != 0:
        fail("ffmpeg.encode_aac", out.strip()[-800:])
        return h264
    wav = os.path.join(tmp, "test.wav")
    rc, out = run([ffmpeg, "-hide_banner", "-y", "-i", aac, "-c:a", "pcm_s16le",
                   wav], env=env)
    # sine= is mono s16: 44100 * 2 bytes per second.
    if rc != 0 or os.path.getsize(wav) < 44100 * 2 * 0.9:
        fail("ffmpeg.decode_aac", out.strip()[-800:])
    else:
        ok("ffmpeg.aac_roundtrip", "1 s sine -> AAC -> PCM")
    return h264


def encode_with_h264enc(bins, libs, tmp):
    """Produce an H.264 stream with OpenH264's own h264enc from a synthetic
    YUV420 sequence (no FFmpeg needed). Returns the path or None."""
    enc = find_exe(bins, "h264enc")
    cfg = None
    for d in bins:
        c = os.path.join(d, "openh264-config", "welsenc.cfg")
        if os.path.isfile(c):
            cfg = c
            break
    if not enc or not cfg:
        return None
    w, h, n = 320, 240, 25
    yuv = os.path.join(tmp, "in.yuv")
    with open(yuv, "wb") as fh:
        for i in range(n):
            # moving gradient: Y plane, then flat U and V
            fh.write(bytes(((x + y + 3 * i) & 0xFF) for y in range(h) for x in range(w)))
            fh.write(bytes([128 + (i % 16)]) * (w * h // 4))
            fh.write(bytes([128 - (i % 16)]) * (w * h // 4))
    out_264 = os.path.join(tmp, "enc.264")
    # h264enc: -dw/-dh are per spatial layer (layer index first); one layer,
    # configured from layer2.cfg next to welsenc.cfg.
    layer_cfg = os.path.join(os.path.dirname(cfg), "layer2.cfg")
    rc, out = run([enc, cfg, "-org", yuv, "-sw", str(w), "-sh", str(h),
                   "-frms", str(n), "-bf", out_264, "-numl", "1",
                   "-lconfig", "0", layer_cfg, "-dw", "0", str(w), "-dh", "0", str(h)],
                  env=exe_env(libs), timeout=120, cwd=os.path.dirname(cfg))
    if rc != 0 or not os.path.exists(out_264) or not os.path.getsize(out_264):
        fail("openh264.h264enc", "rc={0} {1}".format(rc, out.strip()[-600:]))
        return None
    ok("openh264.h264enc", "encoded {0} synthetic frames ({1} bytes)".format(
        n, os.path.getsize(out_264)))
    return out_264


def check_openh264(bins, libs, tmp, h264_stream, executables=True):
    lib_path = find_lib(libs, "openh264")
    if not lib_path:
        fail("openh264.lib", "libopenh264 not staged in {0}".format(libs))
    else:
        if SYS == "Windows":
            os.add_dll_directory(libs)
        lib = ctypes.CDLL(lib_path)

        class OpenH264Version(ctypes.Structure):
            _fields_ = [("uMajor", ctypes.c_uint), ("uMinor", ctypes.c_uint),
                        ("uRevision", ctypes.c_uint), ("uReserved", ctypes.c_uint)]
        lib.WelsGetCodecVersion.restype = OpenH264Version
        v = lib.WelsGetCodecVersion()
        if v.uMajor >= 2:
            ok("openh264.lib", "OpenH264 {0}.{1}.{2} loads, encoder/decoder "
                               "entry points {3}".format(
                                   v.uMajor, v.uMinor, v.uRevision,
                                   "present" if hasattr(lib, "WelsCreateSVCEncoder")
                                   and hasattr(lib, "WelsCreateDecoder") else "MISSING"))
        else:
            fail("openh264.lib", "unexpected version {0}.{1}".format(v.uMajor, v.uMinor))

    if not executables:
        skip("openh264.h264dec", "profile ships no executables; library check only")
        return
    dec = find_exe(bins, "h264dec")
    if not dec:
        if SYS == "Windows":
            skip("openh264.h264dec", "vcpkg's OpenH264 port builds no console tools")
        else:
            fail("openh264.h264dec", "executable not staged")
        return
    if not h264_stream:
        h264_stream = encode_with_h264enc(bins, libs, tmp)
    if not h264_stream:
        skip("openh264.h264dec", "no H.264 stream available")
        return
    yuv = os.path.join(tmp, "dec.yuv")
    rc, out = run([dec, h264_stream, yuv], env=exe_env(libs))
    expected = 320 * 240 * 3 // 2 * 25
    size = os.path.getsize(yuv) if os.path.exists(yuv) else 0
    if rc != 0 or size != expected:
        fail("openh264.h264dec", "rc={0} size={1} expected={2}\n{3}".format(
            rc, size, expected, out.strip()[-600:]))
    else:
        ok("openh264.h264dec", "decoded 25 frames of 320x240 YUV420 "
                               "({0} bytes)".format(size))


def check_libusb(bins, libs):
    lib_path = find_lib(libs, "usb-1.0")
    if not lib_path:
        fail("libusb.lib", "libusb-1.0 not staged in {0}".format(libs))
        return
    if SYS == "Windows":
        os.add_dll_directory(libs)
    lib = ctypes.CDLL(lib_path)
    lib.libusb_init.argtypes = [ctypes.c_void_p]
    lib.libusb_get_device_list.argtypes = [ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_get_device_list.restype = ctypes.c_ssize_t
    lib.libusb_free_device_list.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_exit.argtypes = [ctypes.c_void_p]
    rc = lib.libusb_init(None)
    if rc != 0:
        fail("libusb.lib", "libusb_init returned {0}".format(rc))
        return
    devs = ctypes.c_void_p()
    n = lib.libusb_get_device_list(None, ctypes.byref(devs))
    if n >= 0:
        lib.libusb_free_device_list(devs, 1)
    lib.libusb_exit(None)
    if n < 0:
        # LIBUSB_ERROR_NOT_SUPPORTED (-12) is what a sandbox / container
        # without /dev/bus/usb reports; the library itself still works.
        fail("libusb.lib", "libusb_get_device_list returned {0}".format(n))
        return
    ok("libusb.lib", "libusb_init/get_device_list OK ({0} devices)".format(n))
    listdevs = find_exe(bins, "listdevs")
    if listdevs:
        rc, out = run([listdevs], env=exe_env(libs), timeout=30)
        if rc == 0:
            ok("libusb.listdevs", "runs ({0} lines)".format(len(out.splitlines())))
        else:
            fail("libusb.listdevs", "rc={0} {1}".format(rc, out.strip()[-300:]))


# ---------------------------------------------------------------------------
# executables
# ---------------------------------------------------------------------------

# FreeRDP CLIs exit with COMMAND_LINE_STATUS_PRINT_VERSION (-2003) or
# _PRINT_HELP (-2004) after doing exactly what was asked. POSIX shells
# truncate that to a byte (45 / 44); Windows reports the full 32-bit value
# (4294965293 / 4294965292). normalize_rc() folds all of those to the signed
# value so one list of acceptable codes works on every platform.
CLI_PRINT_VERSION = -2003
CLI_PRINT_HELP = -2004
FREERDP_CLI_OK = (0, CLI_PRINT_VERSION, CLI_PRINT_HELP)


def normalize_rc(rc):
    """Signed 32-bit view of a process exit status, with the POSIX
    single-byte truncation of FreeRDP's negative statuses undone."""
    if rc > 0x7FFFFFFF:
        rc -= 0x100000000
    if 0 < rc < 256:
        for status in (CLI_PRINT_VERSION, CLI_PRINT_HELP):
            if rc == status & 0xFF:
                return status
    return rc


# name -> (args, acceptable return codes, required substring in output)
EXE_SMOKE = {
    "xfreerdp":           (["/version"], FREERDP_CLI_OK, "FreeRDP"),
    "wlfreerdp":          (["/version"], FREERDP_CLI_OK, "FreeRDP"),
    "sdl-freerdp":        (["/version"], FREERDP_CLI_OK, "FreeRDP"),
    "wfreerdp":           (["/version"], FREERDP_CLI_OK, "FreeRDP"),
    "sfreerdp":           (["/version"], FREERDP_CLI_OK, "FreeRDP"),   # client/Sample
    # FreeRDP CLIs return COMMAND_LINE_STATUS_PRINT_VERSION (-2003 -> 45 as
    # an exit byte) after printing the version.
    "freerdp-shadow-cli": (["/version"], FREERDP_CLI_OK, "FreeRDP"),
    "freerdp-proxy":      (["--help"], (0, 1) + FREERDP_CLI_OK, "proxy"),
    "winpr-hash":         (["-u", "user", "-p", "pass"], (0,), ""),
    "ffmpeg":             (["-version"], (0,), "ffmpeg"),
    "ffprobe":            (["-version"], (0,), "ffprobe"),
    "h264dec":            ([], (0, 1, 255), ""),
    "h264enc":            ([], (0, 1, 255), ""),
}


def windows_missing_imports(path, libs, extra_dirs=()):
    """Transitively walk PE imports; report names not found next to the
    executable, in extra_dirs (a Qt runtime), in the Windows system
    directories, or as API sets."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import build_freerdp
    sysdirs = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), d)
               for d in ("System32", "SysWOW64")]
    seen, missing, queue = set(), [], [path]
    while queue:
        f = queue.pop()
        try:
            imports = build_freerdp.pe_imports(f)
        except Exception as e:  # noqa
            missing.append("{0}: unreadable ({1})".format(os.path.basename(f), e))
            continue
        for dll in imports:
            low = dll.lower()
            if low in seen or low.startswith(("api-ms-", "ext-ms-")):
                continue
            seen.add(low)
            local = [os.path.join(d, dll) for d in [libs] + list(extra_dirs)
                     if os.path.isfile(os.path.join(d, dll))]
            if local:
                queue.append(local[0])
            elif not any(os.path.isfile(os.path.join(d, dll)) for d in sysdirs):
                missing.append(dll)
    return sorted(set(missing))


def unresolved_deps(path, libs, extra_dirs=()):
    """Return dynamic dependencies the loader will not find; extra_dirs are
    searched too (the Qt runtime the Qt AAD helper is given at run time)."""
    if SYS == "Linux":
        env = dict(os.environ)
        if extra_dirs:
            env["LD_LIBRARY_PATH"] = os.pathsep.join(list(extra_dirs) + [env.get("LD_LIBRARY_PATH", "")])
        rc, out = run(["ldd", path], env=env)
        missing = [l.split()[0] for l in out.splitlines() if "not found" in l]
        return sorted(set(missing), key=missing.index)  # ldd repeats a name per library needing it
    if SYS == "Darwin":
        missing = []
        for d in dyn_deps(path):
            if d.startswith("@rpath/"):
                rest = d[len("@rpath/"):]
                if not any(os.path.exists(os.path.join(base, rest)) for base in [libs] + list(extra_dirs)):
                    missing.append(d)
            elif d.startswith(("/usr/lib/", "/System/Library/")):
                continue  # OS libraries: in the dyld shared cache, not on disk
            elif d.startswith("/") and not os.path.exists(d):
                missing.append(d)
        return missing
    return []  # Windows: PATH-based; the smoke run below is the check


QT_HELPER = "freerdp-qt-aad-helper"
# What Qt WebEngine needs from the system (Qt's own wheels bundle none of it).
QT_WEBENGINE_SYSTEM_LIBS = ("libnss3", "libsmime3", "libnssutil3", "libnspr4", "libplc4", "libplds4")


def _is_qt_library(name):
    base = os.path.basename(name).lower()
    return base.startswith(("libqt6", "qt6")) or ".framework" in name.lower() and "/qt" in name.lower()


def qt_runtime_for_helper(libs):
    """
    The Qt runtime the Qt AAD helper is checked against: (runtime, note, error).
    Qt is not shipped (Qt WebEngine is ~150 MB compressed, beyond PyPI's file
    limit); at run time pyfreerdpnative.aad gives the helper the user's Qt. In
    CI that Qt is the one it was built with (QT_ROOT_DIR, aqtinstall), looked
    up the way users' PYFREERDP_QT_DIR is. A Qt named explicitly must be usable:
    falling back to another would hide exactly what is being checked.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    if not os.environ.get("PYFREERDP_QT_DIR") and os.environ.get("QT_ROOT_DIR"):
        os.environ["PYFREERDP_QT_DIR"] = os.environ["QT_ROOT_DIR"]
    from pyfreerdpnative import aad
    needed = aad.helpers(libs).get("qt", {}).get("qt_version")
    explicit = os.environ.get("PYFREERDP_QT_DIR")
    if explicit:
        candidates = [aad._qt_from_directory(explicit)]
        if candidates[0] is None:
            return None, None, ("{0}: the Qt at {1} is not a Qt WebEngine runtime (no "
                                "QtWebEngineProcess / Qt6WebEngineCore)".format(QT_HELPER, explicit))
    else:
        candidates = aad.qt_runtimes()
    for runtime in candidates:
        if runtime.get("libdir") and (not needed or not runtime["version"]
                                      or aad._version_tuple(runtime["version"]) >= aad._version_tuple(needed)):
            note = "{0} resolves against {1} Qt {2}".format(QT_HELPER, runtime["source"], runtime["version"] or "?")
            if runtime.get("missing"):
                note += " (to show its window it also needs {0})".format(runtime["missing"])
            return runtime, note, None
        if explicit:
            return None, None, "{0}: the Qt at {1} is {2}, older than the {3} it was built with".format(
                QT_HELPER, explicit, runtime["version"], needed)
    return None, ("{0}: no Qt {1}+ runtime here (PYFREERDP_QT_DIR / QT_ROOT_DIR, PySide6-WebEngine) - "
                  "its Qt libraries were not checked".format(QT_HELPER, needed or "6")), None


def check_executables(bins, libs, tmp):
    exes = []
    for d in bins:
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                p = os.path.join(d, fn)
                if os.path.isfile(p) and (fn.lower().endswith(".exe")
                                          if SYS == "Windows"
                                          else os.access(p, os.X_OK)
                                          and "." not in fn):
                    exes.append(p)
    if not exes:
        fail("executables", "no executables staged in {0}".format(bins))
        return
    env = exe_env(libs)
    problems = []
    notes = []
    tested = 0
    for p in exes:
        name = os.path.basename(p)
        if name.lower().endswith(".exe"):
            name = name[:-4]
        extra_dirs = []
        if name == QT_HELPER:
            runtime, note, error = qt_runtime_for_helper(libs)
            if error:
                problems.append(error)
                continue
            notes.append(note)
            extra_dirs = [runtime["libdir"]] if runtime else []
        miss = unresolved_deps(p, libs, extra_dirs)
        if name == QT_HELPER:
            if SYS == "Windows":  # no loader dry run there: walk the imports
                miss = windows_missing_imports(p, libs, extra_dirs)
            if not extra_dirs:  # no Qt here: everything but Qt itself must resolve
                miss = [m for m in miss if not _is_qt_library(m)]
            tested += 1
        if miss:
            hint = ""
            if name == QT_HELPER and any(m.startswith(QT_WEBENGINE_SYSTEM_LIBS) for m in miss):
                hint = (" - Qt WebEngine's system libraries (NSS/NSPR for certificates, not part of "
                        "Qt): install the nss and nspr packages")
            problems.append("{0}: unresolved {1}{2}".format(name, miss, hint))
            continue
        if name == "winpr-makecert":
            out_dir = os.path.join(tmp, "cert")
            os.makedirs(out_dir)
            rc, out = run([p, "-rdp", "-silent", "-path", out_dir, "-n", "test"],
                          env=env)
            if rc != 0 or not os.path.isfile(os.path.join(out_dir, "test.crt")):
                problems.append("winpr-makecert: rc={0} {1}".format(
                    rc, out.strip()[-300:]))
            tested += 1
            continue
        if name == "sfreerdp-server":
            tested += 1  # exercised by --loopback; here: deps resolve
            continue
        if name == "listdevs":
            continue  # covered by libusb check
        if name == "wlfreerdp" and not os.environ.get("WAYLAND_DISPLAY"):
            continue  # needs a Wayland compositor even for /version
        spec = EXE_SMOKE.get(name)
        if not spec:
            continue
        args, codes, needle = spec
        rc, out = run([p] + args, env=env, timeout=60)
        rc = normalize_rc(rc)
        if rc not in codes or (needle and needle.lower() not in out.lower()):
            detail = out.strip()[-300:]
            if SYS == "Windows" and rc & 0xFFFFFFFF == 0xC0000135:
                detail = "STATUS_DLL_NOT_FOUND; unresolved imports: {0}".format(
                    windows_missing_imports(p, libs))
            problems.append("{0} {1}: rc={2} {3}".format(
                name, " ".join(args), rc, detail))
        tested += 1
    if problems:
        fail("executables", "; ".join(problems))
    else:
        ok("executables", "{0} staged, {1} smoke-tested, all deps resolve{2}".format(
            len(exes), tested, "".join("; " + n for n in notes)))


# ---------------------------------------------------------------------------
# loopback: sample server + X11 client
# ---------------------------------------------------------------------------

def check_loopback(bins, libs, tmp, headless=False, movie=None):
    if SYS != "Linux":
        skip("loopback", "only implemented for Linux (xvfb + xfreerdp)")
        return
    server = find_exe(bins, "sfreerdp-server")
    client_name = "sfreerdp" if headless else "xfreerdp"
    client = find_exe(bins, client_name)
    makecert = find_exe(bins, "winpr-makecert")
    if not (server and client and makecert):
        fail("loopback", "need sfreerdp-server, {0} and winpr-makecert staged".format(client_name))
        return
    if not headless and not shutil.which("xvfb-run"):
        fail("loopback", "xvfb-run not installed (apt-get install xvfb)")
        return
    env = exe_env(libs)
    cert_dir = os.path.join(tmp, "loopcert")
    os.makedirs(cert_dir)
    rc, out = run([makecert, "-rdp", "-silent", "-path", cert_dir, "-n", "server"],
                  env=env)
    if rc != 0:
        fail("loopback", "makecert failed: {0}".format(out.strip()[-300:]))
        return
    port = 33890 + (os.getpid() % 1000)
    srv_log = open(os.path.join(tmp, "server.log"), "w+")
    # NB: no --local-only - that makes sfreerdp listen on a Unix socket only.
    # The activation markers are WLog_DBG, hence WLOG_LEVEL=DEBUG.
    srv_env = dict(env, WLOG_LEVEL="DEBUG")
    srv_cmd = [server, "--port={0}".format(port),
               "--cert={0}".format(os.path.join(cert_dir, "server.crt")),
               "--key={0}".format(os.path.join(cert_dir, "server.key"))]
    if shutil.which("stdbuf"):
        srv_cmd = ["stdbuf", "-oL", "-eL"] + srv_cmd
    srv = subprocess.Popen(srv_cmd, stdout=srv_log, stderr=subprocess.STDOUT,
                           env=srv_env, cwd=tmp)
    time.sleep(2)
    try:
        if srv.poll() is not None:
            srv_log.seek(0)
            fail("loopback", "server exited early: {0}".format(srv_log.read()[-600:]))
            return
        cli_cmd = [] if headless else ["xvfb-run", "-a", "-s", "-screen 0 1024x768x24"]
        cli_cmd += [client, "/v:127.0.0.1:{0}".format(port), "/cert:ignore", "/sec:tls",
                    "/u:test", "/p:test", "/size:640x480", "+clipboard", "/dvc:rdaccess",
                    "/sound:sys:fake" if headless else "/sound", "/log-level:INFO"]
        if movie:
            cli_cmd.append("/dvc:rdpecam,sys:movie,file:" + movie)
        rc, cli_out = run(cli_cmd, env=env, timeout=12)  # killed by timeout
        time.sleep(1)
        srv_log.flush()
        srv_log.seek(0)
        s_out = srv_log.read()
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()
        srv_log.close()
    markers = ["We've got a client", "is activated", "RDPSND Activated"]
    missing = [m for m in markers if m not in s_out]
    # Dynamic channels the server opened and the client accepted.
    dvcs = sorted(set(l.split("Loading Dynamic Virtual Channel ")[1].split()[0]
                      for l in cli_out.splitlines()
                      if "Loading Dynamic Virtual Channel " in l))
    if movie and ("rdpecam" not in dvcs or "Loaded movie HAL for ecam" not in cli_out):
        fail("camera.movie", "rdpecam did not load the generated video: " + cli_out[-1000:])
    elif movie:
        ok("camera.movie", "rdpecam opened the generated H.264 test video")
    if missing:
        fail("loopback", "server log lacks {0}\n--- server ---\n{1}\n--- client ---\n"
                         "{2}".format(missing, s_out[-1500:], cli_out[-1500:]))
    else:
        ok("loopback", "TLS session activated; RDPSND static channel negotiated; "
                       "dynamic channels opened: {0}".format(", ".join(dvcs) or "none"))


# ---------------------------------------------------------------------------

def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--libs", default=os.path.join(repo_root(), "pyfreerdpnative", "_libs"))
    p.add_argument("--bin", default=None,
                   help="executables dir (default: <libs>/../_bin and <libs>)")
    p.add_argument("--profile", default="full",
                   choices=("full", "minimal", "client-only", "server-only"))
    p.add_argument("--require-modules", action="store_true",
                   help="verify the native dependencies and backends of desktop CI builds")
    p.add_argument("--media", action="store_true",
                   help="require the media integration of --edition")
    p.add_argument("--edition", choices=("standard", "ffmpeg", "openh264", "media", "media-gpl"),
                   default="media",
                   help="which media stack the package was built with")
    p.add_argument("--executables", action="store_true")
    p.add_argument("--loopback", action="store_true")
    p.add_argument("--headless", action="store_true",
                   help="use sfreerdp instead of X11 and Xvfb for --loopback")
    p.add_argument("--no-usb", action="store_true",
                   help="skip libusb runtime probing (containers without USB)")
    p.add_argument("--require-version", type=int, metavar="N",
                   help="exit 0 if this script is version N, else exit 2")
    p.add_argument("--kerberos", choices=("on", "off", "auto"), default="auto",
                   help="on: require a live krb5 backend (Linux default, "
                        "Windows native SSPI); off: require it compiled out; "
                        "auto: Linux/Windows or bundled Homebrew krb5 -> on.")
    args = p.parse_args()
    if args.edition == "media-gpl":
        args.media = True
    if args.require_version is not None:
        if args.require_version != BUILD_SCRIPT_VERSION:
            sys.stderr.write("{0} is version {1}, workflow expects {2}: stale "
                             "scripts/ directory\n".format(
                                 os.path.basename(__file__),
                                 BUILD_SCRIPT_VERSION, args.require_version))
            return 2
        print("[{0}] version {1} OK".format(os.path.basename(__file__),
                                            BUILD_SCRIPT_VERSION))
        return 0

    libs = os.path.abspath(args.libs)
    bins = [args.bin] if args.bin else [
        os.path.join(os.path.dirname(libs), "_bin"), libs]
    tmp = tempfile.mkdtemp(prefix="pyfreerdpnative-validate-")
    print("[validate] libs={0} bins={1}".format(libs, bins))

    want = ["winpr3", "freerdp3"]
    if args.profile in ("full", "minimal", "client-only"):
        want.append("freerdp-client3")
    if args.profile in ("full", "minimal", "server-only"):
        want.append("freerdp-server3")
    paths = check_libs(libs, want)
    if paths:
        check_channels(paths, media=args.media, edition=args.edition if args.media else "standard",
                       require_modules=args.require_modules)
        if args.require_modules and "freerdp-client3" in paths:
            check_modules(libs, paths)
        if args.kerberos == "auto":
            expect = (True if SYS in ("Linux", "Windows")
                      else os.environ.get("PYFREERDP_KRB5") == "1"
                      or bool(glob.glob(os.path.join(libs, "libkrb5.*dylib"))))
        else:
            expect = args.kerberos == "on"
        check_kerberos(paths, expect)
        if args.media and args.edition != "standard":
            check_media(libs, paths, args.edition)
    h264 = None
    if args.media and args.edition != "standard":
        if args.edition in ("ffmpeg", "media", "media-gpl"):
            check_ffmpeg_libs(libs, args.edition)
            h264 = check_ffmpeg(bins, libs, tmp,
                                with_openh264=(args.edition in ("media", "media-gpl")),
                                with_x264=(args.edition == "media-gpl"),
                                executables=args.executables)
        if args.edition in ("openh264", "media", "media-gpl"):
            check_openh264(bins, libs, tmp, h264, executables=args.executables)
        if not args.no_usb:
            check_libusb(bins, libs)
    if args.executables:
        check_executables(bins, libs, tmp)
    if args.loopback:
        check_loopback(bins, libs, tmp, headless=args.headless, movie=h264)

    failed = [r for r in RESULTS if not r[1]]
    print("\n[validate] {0} passed, {1} failed".format(
        len(RESULTS) - len(failed), len(failed)))
    shutil.rmtree(tmp, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
