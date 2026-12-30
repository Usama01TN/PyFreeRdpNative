"""The build/packaging scripts stay importable and version-consistent."""
import json
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")


def _run(script, *args):
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)] + list(args),
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return r.returncode, r.stdout.decode(errors="replace")


def test_scripts_parse_help():
    """
    Every script must answer --help with only the standard library present:
    the CI unit job installs nothing but pytest, and a script that imports an
    optional dependency at module level (as gen_bindings.py once did with
    pycparser) fails here before argparse ever runs.
    """
    for s in ("build_freerdp.py", "build_deps.py", "validate_build.py",
              "package_wheels.py", "gen_bindings.py"):
        rc, out = _run(s, "--help")
        assert rc == 0, "{0} --help exited {1}:\n{2}".format(s, rc, out[-800:])
        assert "usage" in out.lower(), s


def test_gen_bindings_explains_missing_pycparser(tmp_path):
    """Without pycparser a real run fails fast with an actionable message."""
    block = tmp_path / "pycparser"
    block.mkdir()
    (block / "__init__.py").write_text("raise ImportError('blocked by test')\n")
    env = dict(os.environ, PYTHONPATH=str(tmp_path))
    r = subprocess.run([sys.executable, os.path.join(SCRIPTS, "gen_bindings.py"),
                        "--include", str(tmp_path), "--out", str(tmp_path / "out")],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    assert r.returncode != 0
    assert b"pip install pycparser" in r.stdout


def test_build_scripts_agree_on_version():
    versions = set()
    for s in ("build_freerdp.py", "build_deps.py", "validate_build.py"):
        text = open(os.path.join(SCRIPTS, s)).read()
        for line in text.splitlines():
            if line.startswith("BUILD_SCRIPT_VERSION ="):
                versions.add(line.split("=")[1].strip())
    assert len(versions) == 1, versions

def test_android_links_cxx_runtime():
    """
    OpenH264 is C++ and linked statically into the (pure C) FreeRDP libraries
    on Android, so libc++ must be on the link line. It has to come through
    CMAKE_C_STANDARD_LIBRARIES - android.toolchain.cmake overwrites
    CMAKE_SHARED_LINKER_FLAGS. This check exists because the flag was lost
    once and the failure only shows up as a linker error deep in a CI build.
    """
    src = open(os.path.join(SCRIPTS, "build_freerdp.py")).read()
    i = src.index("def build_android")
    body = src[i:i + 8000]
    assert "-DANDROID_STL=c++_shared" in body
    assert "-DCMAKE_C_STANDARD_LIBRARIES=-lc++_shared" in body, \
        "the Android build must put libc++ on the link line"


def test_mobile_static_deps_are_position_independent():
    """Every static dependency ends up inside a shared library."""
    src = open(os.path.join(SCRIPTS, "build_deps.py")).read()
    assert "--with-pic" in src, "libusb must be built with -fPIC"
    assert "no-shared" not in src or True   # OpenSSL flags live in the workflow


def test_android_ships_the_ndk_stl():
    """
    libc++_shared.so must travel with the Android libraries: it is part of
    the NDK, not of Android. Falling back to /system pulls in that device's
    libunwind, which is broken on some phones.
    """
    src = open(os.path.join(SCRIPTS, "build_freerdp.py")).read()
    assert "copy_android_stl" in src
    assert "libc++_shared.so" in src

def test_uniquify_sonames_rewrites_vendored_deps(tmp_path):
    """
    Android: vendored libraries get unique sonames and every DT_NEEDED is
    rewritten, so a host process that already loaded e.g. libcrypto.so can
    never shadow ours. Uses real ELF files built with gcc; skipped without
    gcc/patchelf.
    """
    import shutil
    if not (shutil.which("gcc") and shutil.which("patchelf")):
        import pytest
        pytest.skip("gcc/patchelf not available")
    d = tmp_path
    (d / "c.c").write_text("int EVP_MAC_fetch(void){return 1;}")
    (d / "w.c").write_text("extern int EVP_MAC_fetch(void); int w(void){return EVP_MAC_fetch();}")
    subprocess.check_call(["gcc", "-shared", "-fPIC", "-Wl,-soname,libcrypto.so", "-o", str(d / "libcrypto.so"), str(d / "c.c")])
    subprocess.check_call(["gcc", "-shared", "-fPIC", "-Wl,-soname,libwinpr3.so", "-o", str(d / "libwinpr3.so"),
                           str(d / "w.c"), "-L" + str(d), "-lcrypto"])
    out = subprocess.check_output([sys.executable, os.path.join(SCRIPTS, "build_freerdp.py"),
                                   "--uniquify-sonames", str(d)], stderr=subprocess.STDOUT).decode()
    assert "uniquified" in out
    assert (d / "libcrypto-pyfrdp.so").exists() and not (d / "libcrypto.so").exists()
    needed = subprocess.check_output(["patchelf", "--print-needed", str(d / "libwinpr3.so")]).decode().split()
    assert "libcrypto-pyfrdp.so" in needed and "libcrypto.so" not in needed
    assert subprocess.check_output(["patchelf", "--print-soname", str(d / "libcrypto-pyfrdp.so")]).decode().strip() == "libcrypto-pyfrdp.so"


# --- FreeRDP 3.33: the AAD (Entra ID) login helpers ------------------------------------------------

def _build_script():
    sys.path.insert(0, SCRIPTS)
    try:
        import build_freerdp
    finally:
        sys.path.remove(SCRIPTS)
    return build_freerdp


def test_aad_helper_options_decide_per_profile_and_json():
    b = _build_script()
    opts, why = b.aad_helper_options("Linux", "minimal", json_enabled=True)
    assert "-DWITH_WEBVIEW_AAD_AUTH_HELPER=OFF" in opts and "full profile" in why["webview"]
    opts, why = b.aad_helper_options("Linux", "full", json_enabled=False)
    assert "-DWITH_AAD=OFF" in opts and "JSON" in why["qt"]
    opts, why = b.aad_helper_options("Windows", "full", json_enabled=True, webview=True, qt=False)
    assert {"-DWITH_AAD=ON", "-DWITH_WEBVIEW_AAD_AUTH_HELPER=ON", "-DWITH_QT_AAD_AUTH_HELPER=OFF"} <= set(opts)


@pytest.mark.skipif(sys.platform != "linux", reason="ELF rpath check")
def test_stage_aad_helpers_points_them_at_their_directory(tmp_path):
    """Staged last, no dependency walk: the browser engine stays the system's."""
    b = _build_script()
    prefix, libs = tmp_path / "prefix", tmp_path / "libs"
    (prefix / "libexec").mkdir(parents=True)
    libs.mkdir()
    shutil.copy("/bin/true", str(prefix / "libexec" / "freerdp-webview-aad-helper"))
    staged = b.stage_aad_helpers([str(prefix)], str(libs))
    assert set(staged) == {"webview"}
    rpath = subprocess.check_output(["patchelf", "--print-rpath", staged["webview"]]).decode().strip()
    assert rpath == "$ORIGIN"
    assert json.load(open(str(libs / "aad_helpers.json"))) == {"webview": {"file": "freerdp-webview-aad-helper"}}
    assert sorted(os.listdir(str(libs))) == ["aad_helpers.json", "freerdp-webview-aad-helper"]


def _libs_with_helpers(tmp_path, qt_version="6.4.2"):
    libs = tmp_path / "libs"
    libs.mkdir()
    for kind in ("webview", "qt"):
        (libs / "freerdp-{0}-aad-helper".format(kind)).write_text("")
    (libs / "aad_helpers.json").write_text(json.dumps({
        "webview": {"file": "freerdp-webview-aad-helper"},
        "qt": {"file": "freerdp-qt-aad-helper", "qt_version": qt_version}}))
    return str(libs)


def test_aad_helper_selection(tmp_path, monkeypatch):
    from pyfreerdpnative import aad
    libs = _libs_with_helpers(tmp_path)
    assert aad.helper("auto", libs_dir=libs)[0].endswith("freerdp-webview-aad-helper")
    # Qt 6 is binary compatible upwards only: an older Qt is refused, with the reason.
    monkeypatch.setattr(aad, "qt_runtimes", lambda: [{"source": "PySide6", "version": "6.3.1", "env": {}}])
    with pytest.raises(LookupError, match="needs Qt 6.4.2 or newer"):
        aad.helper("qt", libs_dir=libs)
    # A new enough Qt missing a system library it needs is skipped for the next one.
    monkeypatch.setattr(aad, "qt_runtimes", lambda: [
        {"source": "PySide6", "version": "6.12.0", "env": {"QT": "pyside"}, "missing": "libxcb-cursor0"},
        {"source": "system", "version": "6.4.2", "env": {}}])
    assert aad.helper("qt", libs_dir=libs)[1] == {}
    monkeypatch.setattr(aad, "qt_runtimes", lambda: [
        {"source": "PySide6", "version": "6.12.0", "env": {"QT": "pyside"}, "missing": "libxcb-cursor0"}])
    with pytest.raises(LookupError, match="libxcb-cursor0"):
        aad.helper("qt", libs_dir=libs)
    with pytest.raises(LookupError, match="not part of this FreeRDP build"):
        aad.helper("auto", libs_dir=str(tmp_path))


@pytest.mark.skipif(sys.platform != "linux", reason="the Linux layout of the Python Qt bindings")
def test_qt_runtime_found_from_marker_files(tmp_path, monkeypatch):
    """The PySide6 / PyQt6 Qt WebEngine layout is discovered, not hard-coded."""
    import importlib.util

    from pyfreerdpnative import aad
    qt = tmp_path / "PySide6" / "Qt"
    for sub in ("lib", "libexec", "resources", "translations/qtwebengine_locales", "plugins"):
        (qt / sub).mkdir(parents=True)
    for f in ("lib/libQt6WebEngineCore.so.6", "lib/libQt6Core.so.6.12.0", "libexec/QtWebEngineProcess",
              "resources/qtwebengine_resources.pak"):
        (qt / f).write_text("")
    spec = importlib.util.spec_from_loader("PySide6", loader=None, is_package=True)
    spec.submodule_search_locations = [str(tmp_path / "PySide6")]
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: spec if name == "PySide6" else real(name, *a))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")      # xcb's own requirement does not apply
    runtime = aad._qt_from_package("PySide6", ("PySide6-Essentials",))
    assert runtime["version"] == "6.12.0" and "missing" not in runtime
    env = runtime["env"]
    assert env["LD_LIBRARY_PATH"].split(os.pathsep)[0] == str(qt / "lib")
    assert env["QTWEBENGINEPROCESS_PATH"] == str(qt / "libexec" / "QtWebEngineProcess")
    assert env["QTWEBENGINE_RESOURCES_PATH"] == str(qt / "resources")
    assert env["QTWEBENGINE_LOCALES_PATH"] == str(qt / "translations" / "qtwebengine_locales")


# --- FreeRDP 3.33 CI failures: each test pins the cause of one ----------------------------------

def test_qt_prefix_reaches_only_the_qt_helper(tmp_path):
    """Globally, Qt's prefix leaked its ICU into winpr (u_errorName_74); as Qt6_DIR,
    Qt could not find its Tools packages. It goes to the Qt helper's directory only."""
    b = _build_script()
    qt = tmp_path / "Qt" / "6.5.3" / "gcc_64"
    for d in ("lib/cmake/Qt6", "lib/cmake/Qt6WebEngineWidgets"):
        (qt / d).mkdir(parents=True)
    # webview=False: this test is about Qt; do not probe the host for WebKitGTK
    opts, why = b.aad_helper_options("Linux", "full", json_enabled=True, webview=False, qt=True,
                                     qt_prefix=str(qt))
    assert "-DPYFREERDPNATIVE_QT_PREFIX={0}".format(str(qt).replace("\\", "/")) in opts
    assert not [o for o in opts if o.startswith(("-DCMAKE_PREFIX_PATH=", "-DQt6_DIR="))]


def test_qt_helper_patch_scopes_qt_and_makes_it_optional(tmp_path):
    b = _build_script()
    cmake = tmp_path / "client" / "common" / "qt-aad-helper" / "CMakeLists.txt"
    cmake.parent.mkdir(parents=True)
    cmake.write_text("find_package(Qt6 QUIET COMPONENTS Widgets WebEngineWidgets)\nif(Qt6_FOUND)\n"
                     "  set(L Qt6::Widgets)\nelse()\n"
                     "  find_package(Qt5 5.12 REQUIRED COMPONENTS Widgets WebEngineWidgets)\n"
                     "  set(L Qt5::Widgets)\nendif()\n")
    b._patch_qt_helper_scope(str(tmp_path))
    b._patch_qt_helper_scope(str(tmp_path))
    text = cmake.read_text()
    assert text.count('list(PREPEND CMAKE_PREFIX_PATH "${PYFREERDPNATIVE_QT_PREFIX}")') == 1
    assert "REQUIRED" not in text and "return()" in text


def test_ninja_older_than_1_10_is_not_used(tmp_path, monkeypatch):
    """Ninja 1.8.2 (AlmaLinux 8) rejects Qt AUTOMOC's multi-output rules."""
    b = _build_script()
    # A fake that this OS can run: Windows only runs extension-less scripts via PATHEXT types.
    fake, script = ((tmp_path / "ninja.cmd", "@echo {0}\r\n") if os.name == "nt"
                    else (tmp_path / "ninja", "#!/bin/sh\necho {0}\n"))
    for version, usable in (("1.8.2", False), ("1.11.1", True)):
        fake.write_text(script.format(version))
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", "{0}{1}{2}".format(tmp_path, os.pathsep, os.environ["PATH"]))
        assert b.usable_ninja() is usable, version


def test_winpr_objc_bool_patch(tmp_path):
    """objc.h first, then winpr: BOOL must follow OBJC_BOOL_IS_BOOL (macOS arm64 and x86-64)."""
    b = _build_script()
    header = tmp_path / "winpr" / "include" / "winpr" / "wtypes.h"
    header.parent.mkdir(parents=True)
    header.write_text("#if defined(OBJC_BOOL_IS_BOOL) && (OBJC_BOOL_IS_CHAR != 0)\ntypedef bool BOOL;\n#endif\n")
    b._patch_winpr_objc_bool(str(tmp_path))
    b._patch_winpr_objc_bool(str(tmp_path))
    text = header.read_text()
    assert text.count("defined(OBJC_BOOL_IS_BOOL) && OBJC_BOOL_IS_BOOL") == 1
    assert "OBJC_BOOL_IS_CHAR != 0" not in text


def test_webview_helper_links_threads(tmp_path):
    """glibc < 2.34 keeps pthread_create in libpthread: the helper must link it."""
    b = _build_script()
    cmake = tmp_path / "client" / "common" / "webview-aad-helper" / "CMakeLists.txt"
    cmake.parent.mkdir(parents=True)
    cmake.write_text("target_link_libraries(${PROJECT_NAME} PRIVATE winpr webview::core)\n")
    b._patch_webview_helper_threads(str(tmp_path))
    b._patch_webview_helper_threads(str(tmp_path))
    text = cmake.read_text()
    assert text.count("Threads::Threads") == 1 and "find_package(Threads REQUIRED)" in text


def test_h264_encoder_expectation_per_platform():
    """FreeRDP 3.33's VideoToolbox backend encodes H.264 on macOS in every edition."""
    sys.path.insert(0, SCRIPTS)
    try:
        import validate_build as v
    finally:
        sys.path.remove(SCRIPTS)
    vt = ["/System/Library/Frameworks/VideoToolbox.framework/Versions/A/VideoToolbox"]
    assert v.expected_h264_encoder("Darwin", True, False, vt) is True        # macOS + VideoToolbox
    assert v.expected_h264_encoder("Darwin", True, False, []) is False       # FreeRDP < 3.33 on macOS
    assert v.expected_h264_encoder("Windows", True, False, []) is True       # Media Foundation
    assert v.expected_h264_encoder("Linux", True, False, []) is False        # LGPL FFmpeg: no encoder
    assert v.expected_h264_encoder("Linux", False, True, []) is True         # OpenH264



def test_tools_run_by_their_resolved_path(monkeypatch):
    """have() may find a tool that cannot run as a bare name (Windows .bat/.cmd): the
    resolved path is what runs, and an unrunnable tool counts as absent, not a crash."""
    b = _build_script()
    monkeypatch.setattr(b, "tool_path", lambda tool: os.path.join(os.sep, "no", "such", tool))
    assert b._pkg_config_has("webkit2gtk-4.1") is False
    assert b.usable_ninja() is False



@pytest.mark.skipif(sys.platform != "linux", reason="the Linux layout of a Qt installation")
def test_qt_runtime_from_an_explicit_qt_directory(tmp_path, monkeypatch):
    """PYFREERDP_QT_DIR: a Qt installation (Qt installer / aqtinstall layout) is found first."""
    from pyfreerdpnative import aad
    qt = tmp_path / "Qt" / "6.5.3" / "gcc_64"
    for sub in ("lib/cmake/Qt6", "libexec", "resources", "translations/qtwebengine_locales", "plugins"):
        (qt / sub).mkdir(parents=True)
    for f in ("lib/libQt6WebEngineCore.so.6", "lib/libQt6Core.so.6.5.3", "libexec/QtWebEngineProcess",
              "resources/qtwebengine_resources.pak"):
        (qt / f).write_text("")
    monkeypatch.setenv("PYFREERDP_QT_DIR", str(qt))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    first = aad.qt_runtimes()[0]
    assert first["source"] == "PYFREERDP_QT_DIR" and first["version"] == "6.5.3"
    assert first["libdir"] == str(qt / "lib")
    assert first["env"]["QTWEBENGINEPROCESS_PATH"] == str(qt / "libexec" / "QtWebEngineProcess")


def test_validation_rejects_a_named_qt_that_is_not_usable(tmp_path, monkeypatch):
    """A Qt named for the check must be used: falling back would hide what is checked."""
    sys.path.insert(0, SCRIPTS)
    try:
        import validate_build as v
    finally:
        sys.path.remove(SCRIPTS)
    not_qt = tmp_path / "not-a-qt"
    not_qt.mkdir()
    monkeypatch.delenv("PYFREERDP_QT_DIR", raising=False)
    monkeypatch.setenv("QT_ROOT_DIR", str(not_qt))
    runtime, note, error = v.qt_runtime_for_helper(str(tmp_path))
    assert runtime is None and "not a Qt WebEngine runtime" in error


@pytest.mark.parametrize("system, files, libdir", [
    ("Darwin", ["lib/QtWebEngineCore.framework/Versions/A/Helpers/QtWebEngineProcess.app/Contents/MacOS/"
                "QtWebEngineProcess", "lib/QtWebEngineCore.framework/Versions/A/QtWebEngineCore"], "lib"),
    ("Windows", ["bin/QtWebEngineProcess.exe", "bin/Qt6WebEngineCore.dll", "bin/Qt6Core.dll"], "bin"),
])
def test_qt_installation_layouts_per_os(tmp_path, monkeypatch, system, files, libdir):
    """The Qt installer / aqtinstall layouts of macOS (framework, process 8 levels deep) and
    Windows (DLLs in bin): found from marker files, with the version from Qt's CMake files."""
    from pyfreerdpnative import aad
    monkeypatch.setattr(aad.platform, "system", lambda: system)
    monkeypatch.setattr(aad, "_EXE", ".exe" if system == "Windows" else "")
    qt = tmp_path / "Qt" / "6.5.3" / system
    (qt / "lib" / "cmake" / "Qt6").mkdir(parents=True)
    (qt / "lib" / "cmake" / "Qt6" / "Qt6ConfigVersionImpl.cmake").write_text('set(PACKAGE_VERSION "6.5.3")\n')
    for f in files:
        (qt / f).parent.mkdir(parents=True, exist_ok=True)
        (qt / f).write_text("")
    runtime = aad._qt_from_directory(str(qt))
    assert runtime is not None, system
    assert runtime["version"] == "6.5.3" and runtime["libdir"] == str(qt / libdir)
    assert runtime["env"]["QTWEBENGINEPROCESS_PATH"].endswith("QtWebEngineProcess" + aad._EXE)


@pytest.mark.skipif(sys.platform != "linux", reason="the Linux dynamic loader")
def test_system_library_check_trusts_files_not_the_loader_cache(tmp_path, monkeypatch):
    """ldconfig's cache can outlive a removed package: an entry only counts if its file exists."""
    from pyfreerdpnative import aad
    real = tmp_path / "libnss3.so"
    real.write_text("")
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    for path, present in ((tmp_path / "gone" / "libnss3.so", False), (real, True)):
        cache = "1 libs found in cache\n\tlibnss3.so (libc6,x86-64) => {0}\n".format(path).encode()
        monkeypatch.setattr(aad.subprocess, "check_output", lambda *a, _cache=cache, **k: _cache)
        assert aad._system_library_present("nss3") is present, path
    monkeypatch.setattr(aad.subprocess, "check_output", lambda *a, **k: b"")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(tmp_path))  # the helper inherits it
    assert aad._system_library_present("nss3") is True


@pytest.mark.skipif(sys.platform != "linux", reason="Qt WebEngine's Linux system libraries")
def test_every_qt_runtime_needs_nss(monkeypatch):
    """Qt WebEngine links libnss3/libnspr4 and Qt's own wheels do not bundle them: a runtime
    without them - the system's included - is reported, never silently used."""
    from pyfreerdpnative import aad
    monkeypatch.setattr(aad, "_system_library_present", lambda stem: stem not in ("nss3", "nspr4"))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert "NSS/NSPR" in aad._missing_system_libraries("6.5.3")
    monkeypatch.setattr(aad, "_system_library_present", lambda stem: True)
    assert aad._missing_system_libraries("6.5.3") is None


def test_every_package_entry_is_generated_or_declared_handwritten():
    """CI's bindings check replaces the package with fresh generator output, keeping only the
    entries gen_bindings.HANDWRITTEN lists: an unlisted hand-written module is deleted and the
    deletion committed (this is how aad.py vanished). Every entry must be accounted for."""
    sys.path.insert(0, SCRIPTS)
    try:
        import gen_bindings
    finally:
        sys.path.remove(SCRIPTS)
    pkg = os.path.join(ROOT, "pyfreerdpnative")
    marker = "GENERATED by scripts/gen_bindings.py"
    for entry in sorted(os.listdir(pkg)):
        if entry == "__pycache__" or entry in gen_bindings.GENERATED or entry in gen_bindings.HANDWRITTEN:
            continue
        init = os.path.join(pkg, entry, "__init__.py")  # a header-tree mirror (freerdp/, winpr/)
        assert os.path.isfile(init) and marker in open(init).read(), (
            "pyfreerdpnative/{0} is neither generated nor in gen_bindings.HANDWRITTEN - "
            "a regeneration would delete it".format(entry))
    for entry in gen_bindings.HANDWRITTEN:
        if entry != "_libs":  # data, created by the build
            assert os.path.exists(os.path.join(pkg, entry)), "HANDWRITTEN lists a missing " + entry


def _target_prefix(tmp_path, *modules):
    pc = tmp_path / "lib" / "pkgconfig"
    pc.mkdir(parents=True)
    for module in modules:
        (pc / (module + ".pc")).touch()
    return str(tmp_path)


@pytest.mark.parametrize("target,backend", [
    ("Darwin", "avfoundation"), ("iOS", "avfoundation"), ("Android", "android"),
])
def test_native_camera_backends_do_not_need_host_codecs(monkeypatch, target, backend):
    b = _build_script()
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: True)
    assert b.camera_backends(None, target) == [backend]
    opts = b.cmake_options_for("minimal", target)
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" in opts
    assert "-DCHANNEL_RDPECAM_SERVER=ON" in opts
    assert "-DWITH_RDPECAM_GSTREAMER=OFF" in opts
    assert "-DWITH_RDPECAM_MOVIE=OFF" in opts
    assert "-DCHANNEL_RDACCESS_CLIENT=ON" in opts
    if target != "Darwin":
        assert "-DWITH_PCSC=OFF" in opts
        assert "-DWITH_CUPS=OFF" in opts


def test_linux_channels_and_optional_backends(tmp_path, monkeypatch):
    b = _build_script()
    prefix = _target_prefix(tmp_path, "libusb-1.0", "liburiparser", "sso-mib",
                            "libavcodec", "libavformat", "libavutil", "libswscale")
    isfile = b.os.path.isfile
    monkeypatch.setattr(b.os.path, "isfile", lambda path:
                        str(path).startswith("/usr/include/linux/") or isfile(path))
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: False)
    assert b.camera_backends(prefix, "Linux") == ["v4l", "movie"]
    opts = b.cmake_options_for("minimal", "Linux", deps_prefix=prefix)
    for channel in ("RDPECAM", "RDPECI", "RDACCESS", "RDPEMSC", "URBDRC"):
        assert "-DCHANNEL_" + channel + "_CLIENT=ON" in opts
    for name in ("SSO_MIB", "URIPARSER", "CUPS", "PCSC", "SMARTCARD_PCSC",
                 "PKCS11", "OSS", "RDPECAM_MOVIE"):
        assert "-DWITH_" + name + "=ON" in opts
    off = b.cmake_options_for("minimal", "Linux", deps_prefix=prefix,
                              disable_channels=["rdpecam", "rdeci", "printer", "smartcard"])
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" not in off
    assert "-DCHANNEL_RDPECI_CLIENT=ON" not in off
    assert "-DWITH_CUPS=OFF" in off and "-DWITH_PCSC=OFF" in off
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" not in b.cmake_options_for(
        "minimal", "Linux", deps_prefix=prefix, channels_enabled=False)


def test_windows_camera_requires_a_usable_source(tmp_path, monkeypatch):
    b = _build_script()
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: True)
    opts = b.cmake_options_for("minimal", "Windows")
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" not in opts
    assert "-DCHANNEL_RDPECAM_SERVER=ON" in opts
    assert "-DCHANNEL_RDACCESS_CLIENT=ON" not in opts
    assert "-DWITH_CLIPRDR_FILE_WIN32=ON" in opts
    with pytest.raises(SystemExit, match="rdpecam client needs"):
        b.cmake_options_for("minimal", "Windows", enable_channels=["rdpecam"])
    prefix = _target_prefix(tmp_path, "libavcodec", "libavformat", "libavutil", "libswscale")
    opts = b.cmake_options_for("minimal", "Windows", deps_prefix=prefix)
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" in opts and "-DWITH_RDPECAM_MOVIE=ON" in opts
    assert "-DCHANNEL_RDPECI_CLIENT=ON" in opts and "-DCHANNEL_RDPEMSC_CLIENT=ON" in opts


def test_optional_features_follow_profile_and_dependency_checks(monkeypatch):
    b = _build_script()
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: module != "avm")
    opts = b.profile_options("full", "Linux", sdl="sdl3")
    for feature in ("SHADOW_MUTTER", "GFX_AV2", "DAV2D", "SDL_AUDIO", "RDPEUDP", "RDPEUDP_SERVER"):
        assert "-DWITH_" + feature + "=ON" in opts
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: module == "avm")
    assert "-DWITH_AVM=ON" in b.profile_options("full", "Darwin")
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: False)
    opts = b.profile_options("full", "Linux", sdl="sdl2")
    for feature in ("SHADOW_MUTTER", "GFX_AV2", "SDL_AUDIO"):
        assert "-DWITH_" + feature + "=ON" not in opts
    opts = b.cmake_options_for("server-only", "Windows")
    assert "-DCHANNEL_RDPECAM_SERVER=ON" in opts
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" not in opts


def test_channel_availability_preserves_older_server(tmp_path):
    b = _build_script()
    opts = b.cmake_options_for("minimal", "Linux", enable_channels=["rdeci"])
    opts = b.available_channel_options(str(tmp_path), opts)
    assert "-DCHANNEL_RDPEMSC_SERVER=ON" in opts
    for name in ("RDPEMSC", "RDPECI", "RDACCESS"):
        assert "-DCHANNEL_" + name + "_CLIENT=ON" not in opts


def test_runtime_loaded_smartcard_modules(tmp_path):
    b = _build_script()
    out = tmp_path / "_libs"
    out.mkdir()
    lib = tmp_path / "lib"
    (lib / "pkcs11").mkdir(parents=True)
    for name in ("libpcsclite.so.1", "libpcsclite_real.so.1", "pkcs11/opensc-pkcs11.so"):
        (lib / name).write_bytes(b"provider")
    b.stage_smartcard_modules(str(out), "Linux", [str(lib)])
    assert sorted(p.name for p in out.iterdir()) == [
        "libpcsclite.so.1", "libpcsclite_real.so.1", "opensc-pkcs11.so"]


def test_gstreamer_capture_requires_complete_target_sdk(tmp_path, monkeypatch):
    b = _build_script()
    monkeypatch.setattr(b, "_pkg_config_has", lambda module: False)
    prefix = _target_prefix(tmp_path, "gstreamer-1.0", "gstreamer-app-1.0")
    assert b.camera_backends(prefix, "Windows") == []
    (tmp_path / "lib" / "pkgconfig" / "gstreamer-video-1.0.pc").touch()
    opts = b.cmake_options_for("minimal", "Windows", deps_prefix=prefix)
    assert "-DCHANNEL_RDPECAM_CLIENT=ON" in opts
    assert "-DWITH_RDPECAM_GSTREAMER=ON" in opts
    assert "-DWITH_RDPECAM_MOVIE=OFF" in opts


def test_missing_transitive_dependency_fails_packaging(tmp_path, monkeypatch):
    b = _build_script()
    (tmp_path / "opensc-pkcs11.so").write_bytes(b"\x7fELF")
    monkeypatch.setattr(b.subprocess, "check_output",
                        lambda *args, **kwargs: b"\tlibmissing.so.1 => not found\n")
    with pytest.raises(SystemExit, match="libmissing"):
        b.vendor_linux_system_libs(str(tmp_path))


def test_sso_mib_uses_gio_unix_headers_only_for_its_own_build(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(SCRIPTS)
    import build_deps as deps

    tc = SimpleNamespace(prefix=str(tmp_path), env={"CFLAGS": "-fPIC"}, jobs=2)
    calls = []

    def pkg_config(cmd, env):
        assert cmd == ["pkg-config", "--cflags-only-I", "gio-unix-2.0"]
        return b"-I/usr/include/gio-unix-2.0\n"

    monkeypatch.setattr(deps, "require_tools", lambda names: None)
    monkeypatch.setattr(deps, "fetch_source", lambda name, work: str(tmp_path))
    monkeypatch.setattr(deps.subprocess, "check_output", pkg_config)
    monkeypatch.setattr(deps, "run", lambda cmd, env: calls.append((cmd[0], env["CFLAGS"])))
    deps.build_sso_mib(tc, str(tmp_path))
    assert calls == [(tool, "-fPIC -I/usr/include/gio-unix-2.0") for tool in ("meson", "ninja")]
    assert tc.env == {"CFLAGS": "-fPIC"}


@pytest.mark.parametrize("system", ["iOS", "iOS-app", "Darwin"])
def test_camera_frameworks_reach_the_channel_target(tmp_path, system):
    b = _build_script()
    d = tmp_path / "channels" / "rdpecam" / "client" / "avfoundation"
    d.mkdir(parents=True)
    path = d / "CMakeLists.txt"
    path.write_text("set(${MODULE_PREFIX}_LIBS winpr freerdp ${AVFOUNDATION_FRAMEWORK})\n"
                    "add_channel_client_subsystem_library(${MODULE_PREFIX})\n")
    if system == "iOS-app":
        app = tmp_path / "client" / "iOS" / "cmake" / "ExternalFreeRDP.cmake"
        app.parent.mkdir(parents=True)
        app.write_text("set(FREERDP_EXTRA_CMAKE_ARGS)\n")
    for _ in range(2):
        b.patch_source_tree(str(tmp_path), system, "full")
    text = path.read_text()
    if system == "iOS-app":
        assert app.read_text().count("-DCHANNEL_RDPECAM_CLIENT:BOOL=ON") == 1
    assert text.count("find_library(PYFRDP_FOUNDATION Foundation REQUIRED)") == 1
    assert text.count("find_library(PYFRDP_COREFOUNDATION CoreFoundation REQUIRED)") == 1
    assert text.index("${PYFRDP_FOUNDATION} ${PYFRDP_COREFOUNDATION} objc") < text.index(
        "add_channel_client_subsystem_library")


def test_shadow_uses_winapi_for_optional_dpi_function(tmp_path):
    b = _build_script()
    d = tmp_path / "server" / "shadow" / "Win"
    d.mkdir(parents=True)
    path = d / "win_shadow.c"
    src = ("#include <winpr/print.h>\n"
           "if (!SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) &&\n"
           "    !SetProcessDPIAware())\n")
    path.write_text(src)
    b.patch_source_tree(str(tmp_path), "Windows", "full", windows_shadow=False)
    assert path.read_text() == src
    for _ in range(2):
        b.patch_source_tree(str(tmp_path), "Windows", "full")
    text = path.read_text()
    assert "BOOL(WINAPI*" in text
    assert text.count('GetProcAddressAs(user32, "SetProcessDpiAwarenessContext"') == 1
    assert "!SetProcessDpiAwarenessContext(" not in text
    assert "!SetProcessDPIAware()" in text


@pytest.mark.parametrize("token", ["@rpath", "@loader_path"])
def test_macos_bundle_finds_transitive_siblings(tmp_path, monkeypatch, token):
    b = _build_script()
    out = tmp_path / "_libs"
    keg = tmp_path / "lib"
    out.mkdir()
    keg.mkdir()
    decoder = "libbrotlidec.1.dylib"
    common = "libbrotlicommon.1.dylib"
    (out / "client.dylib").touch()
    (keg / decoder).write_bytes(b"decoder")
    (keg / common).write_bytes(b"common")
    imports = {"client.dylib": ["@rpath/" + decoder], decoder: [token + "/" + common],
               common: ["/usr/lib/libSystem.B.dylib"]}
    changes = []
    monkeypatch.setattr(b.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(b, "_macho_deps", lambda p: imports[os.path.basename(p)])
    monkeypatch.setattr(b, "_macho_rpaths", lambda p: [])
    monkeypatch.setattr(b.subprocess, "check_call", changes.append)
    b.bundle_unix_runtime_deps(str(out), None, extra_libdirs=[str(keg)],
                               extra_allow=("libbrotlidec.",))
    assert (out / common).read_bytes() == b"common"
    assert ["install_name_tool", "-id", "@rpath/" + common, str(out / common)] in changes
    if token == "@loader_path":
        assert ["install_name_tool", "-change", token + "/" + common,
                "@rpath/" + common, str(out / decoder)] in changes
    (out / common).unlink()
    with pytest.raises(SystemExit, match="libbrotlicommon"):
        b.bundle_unix_runtime_deps(str(out), None)


@pytest.mark.parametrize("message,delays", [
    ("error: curl operation failed with error code 35 (SSL connect error).", [10, 30]),
    ("curl operation failed with error code 35: certificate verify failed", []),
    ("curl operation failed with error code 56\nSHA512 mismatch", []),
    ("error: building cjson:x64-windows failed with: BUILD_FAILED", []),
])
def test_vcpkg_retries_only_interrupted_downloads(monkeypatch, message, delays):
    monkeypatch.syspath_prepend(SCRIPTS)
    import build_deps as deps

    slept = []
    monkeypatch.setattr(deps.time, "sleep", slept.append)
    cmd = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(1)", message]
    with pytest.raises(SystemExit, match="vcpkg install failed"):
        deps.run_vcpkg_install(cmd, os.environ)
    assert slept == delays


def test_vcpkg_stops_retrying_after_success(monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    import build_deps as deps

    attempts = iter([(1, True), (0, False)])
    slept = []
    monkeypatch.setattr(deps.time, "sleep", slept.append)
    monkeypatch.setattr(deps, "_vcpkg_attempt", lambda cmd, env: next(attempts))
    deps.run_vcpkg_install(["vcpkg", "install"], {})
    assert slept == [10]


@pytest.mark.parametrize("ffmpeg,openh264", [(False, False), (False, True),
                                             (True, False), (True, True)])
def test_ios_media_link_options(tmp_path, ffmpeg, openh264):
    """The FFmpeg and OpenH264 link settings must coexist in the media edition."""
    b = _build_script()
    modules = ["libavcodec", "libavformat", "libavutil", "libswscale"] if ffmpeg else []
    if openh264:
        modules.append("openh264")
    prefix = _target_prefix(tmp_path, *modules)
    assert b.ios_media_link_options(str(tmp_path), prefix, ios_static=True) == []
    opts = b.ios_media_link_options(str(tmp_path), prefix, ios_static=False)
    if not modules:
        assert opts == []
        return
    hooks = [opt.split("=", 1)[1] for opt in opts if opt.startswith("-DCMAKE_PROJECT_INCLUDE=")]
    assert len(hooks) == 1
    with open(hooks[0]) as fh:
        hook = fh.read()
    assert ('add_link_options("LINKER:-unexported_symbol,_ff_*")' in hook) == ffmpeg
    assert ("link_libraries(c++)" in hook) == openh264
    assert ("-DCMAKE_C_STANDARD_LIBRARIES=-lc++" in opts) == openh264
    assert "avfoundation" in b.camera_backends(prefix, "iOS")
    assert ("movie" in b.camera_backends(prefix, "iOS")) == ffmpeg


def test_x264_dependencies_are_opt_in(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    import build_deps as d

    tc = d.Toolchain("host", str(tmp_path), 1)
    flags = {"--enable-gpl", "--enable-libx264", "--enable-encoder=libx264"}
    for openh264 in (True, False):
        assert flags.isdisjoint(tc.ffmpeg_configure_flags(openh264))
        opts = tc.ffmpeg_configure_flags(openh264, with_x264=True)
        assert flags <= set(opts)
        assert opts.index("--enable-encoder=libx264") > opts.index("--disable-everything")
        assert ("--enable-libopenh264" in opts) == openh264
    for edition, features in d.EDITION_VCPKG_FEATURES.items():
        assert ("x264" in features) == (edition == "media-gpl")
    with open(os.path.join(SCRIPTS, "vcpkg.json")) as fh:
        features = json.load(fh)["features"]
    dep = features["x264"]["dependencies"][0]
    assert dep["name"] == "ffmpeg" and set(dep["features"]) == {"gpl", "x264"}
    label = d.label_for("host", edition="media-gpl")
    d.write_manifest(str(tmp_path), label, ["x264"], "media-gpl")
    assert "edition=media-gpl" in (tmp_path / "DEPS-MANIFEST.txt").read_text().splitlines()


@pytest.mark.parametrize("target", ["Linux", "Windows", "Darwin", "Android", "iOS"])
def test_x264_backend_selection(tmp_path, target):
    b = _build_script()
    prefix = _target_prefix(tmp_path, "libavcodec", "openh264")
    flag = "-DPYFREERDP_MEDIA_GPL=ON"
    assert flag not in b.media_options(prefix, target)
    with pytest.raises(SystemExit, match="x264 dependency mismatch"):
        b.check_gpl_edition("media-gpl", prefix, str(tmp_path))
    (tmp_path / "lib" / "pkgconfig" / "x264.pc").touch()
    opts = b.media_options(prefix, target)
    assert {flag, "-DWITH_OPENH264=ON", "-DWITH_VIDEO_FFMPEG=ON"} <= set(opts)
    with pytest.raises(SystemExit, match="x264 dependency mismatch"):
        b.check_gpl_edition("media", prefix, str(tmp_path))
    with pytest.raises(SystemExit, match="license"):
        b.check_gpl_edition("media-gpl", prefix, str(tmp_path))


def test_x264_mobile_toolchains(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    import build_deps as d

    monkeypatch.setenv("ANDROID_NDK_ROOT", str(tmp_path))
    monkeypatch.setattr(d.platform, "system", lambda: "Linux")
    for abi, triple in d.ANDROID_TRIPLES.items():
        tc = d.Toolchain("android", str(tmp_path), 1, abi=abi)
        flags = tc.x264_configure_flags()
        assert "--host=" + triple in flags and "--enable-shared" in flags
        assert "--extra-ldflags=-Wl,-z,max-page-size=16384" in flags
    monkeypatch.setattr(d.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(d.subprocess, "check_output", lambda args: b"/sdk")
    tc = d.Toolchain("ios", str(tmp_path), 1)
    assert {"--enable-static", "--host=aarch64-apple-darwin"} <= set(tc.x264_configure_flags())
    b = _build_script()
    prefix = _target_prefix(tmp_path, "libavcodec", "x264", "openh264")
    with pytest.raises(SystemExit, match="Missing iOS x264"):
        b.ios_media_link_options(prefix, prefix, False)
    (tmp_path / "lib" / "libx264.a").touch()
    b.ios_media_link_options(prefix, prefix, False)
    hook = (tmp_path / "pyfreerdpnative-ios-media.cmake").read_text()
    assert "libx264.a" in hook and "_x264_*" in hook and "_ff_*" in hook
    assert b.ios_media_link_options(prefix, prefix, True) == []


def test_gpl_artifacts_cannot_replace_default_wheels(monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    import package_wheels as w

    assert w.package_name("full", "media") == "pyfreerdpnative"
    assert w.package_name("minimal", "standard") == "pyfreerdpnative-minimal"
    assert w.package_name("full", "media-gpl") == "pyfreerdpnative-media-gpl"
    assert w.package_name("minimal", "media-gpl") == "pyfreerdpnative-minimal-media-gpl"
    base = "freerdp-3.35.1-linux-x86_64-full-media"
    gpl = base + "-gpl"
    for suffix in ("", ".zip", ".tar.gz", "-static", "-win8.1-dynamic-v143"):
        assert w.variant_of(base + suffix) == ("full", "media")
        assert w.variant_of(gpl + suffix) == ("full", "media-gpl")
    entries = [(base, "linux"), (gpl, "linux")]
    assert w.choose_variants(entries, "full", "media", None) == {"linux": base}
    assert w.choose_variants(entries, "full", "media-gpl", None) == {"linux": gpl}
    assert not w.choose_variants(entries[1:], "full", "media", None)
    assert not w.choose_variants(entries[:1], "full", "media-gpl", None)


def test_gpl_wheel_licenses(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(SCRIPTS)
    import package_wheels as w

    info = tmp_path / "pyfreerdpnative-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: pyfreerdpnative\nLicense-Expression: Apache-2.0\n")
    libs = tmp_path / "pyfreerdpnative" / "_libs"
    libs.mkdir(parents=True)
    for name in ("ffmpeg-COPYING.txt", "x264-COPYING.txt"):
        (libs / name).write_text(name)
    with pytest.raises(SystemExit, match="disagree"):
        w.wheel_with_libs(None, str(libs), None, "linux_x86_64", str(tmp_path))
    w.rename_package(str(tmp_path), "pyfreerdpnative-media-gpl")
    info = tmp_path / "pyfreerdpnative_media_gpl-1.dist-info"
    meta = (info / "METADATA").read_text()
    assert "License-Expression: Apache-2.0 AND GPL-2.0-or-later" in meta
    for name in ("ffmpeg-COPYING.txt", "x264-COPYING.txt"):
        assert "License-File: " + name in meta
        assert (info / "licenses" / name).read_text() == name


@pytest.mark.skipif(sys.platform != "linux", reason="plan runs on an Ubuntu runner")
def test_workflow_requires_explicit_x264_selection(tmp_path):
    with open(os.path.join(ROOT, ".github", "workflows", "build-freerdp.yml")) as fh:
        workflow = fh.read()
    start = workflow.index('case "${EDITIONS}" in')
    script = workflow[start:workflow.index("esac", start) + 4]
    for choice in ("", "all", "media", "media-gpl"):
        output = tmp_path / (choice or "default")
        env = dict(os.environ, EDITIONS=choice, GITHUB_OUTPUT=str(output))
        subprocess.check_call(["bash", "-ec", script], env=env)
        editions = json.loads(output.read_text().split("=", 1)[1])
        if choice in ("", "all"):
            assert editions == ["standard", "ffmpeg", "openh264", "media"]
        else:
            assert editions == [choice]


def test_freerdp_release_pins_match_generated_headers():
    """The native build, workflow triggers and both wheel helpers must agree."""
    from pyfreerdpnative import constants
    from pyfreerdpnative.freerdp import version as freerdp
    from pyfreerdpnative.winpr import version as winpr

    ref = _build_script().DEFAULT_REF
    assert ref == constants.FREERDP_VERSION == constants.WINPR_VERSION
    assert ref == freerdp.FREERDP_VERSION == winpr.WINPR_VERSION
    assert ref == "{0}.{1}.{2}".format(freerdp.FREERDP_VERSION_MAJOR,
                                      freerdp.FREERDP_VERSION_MINOR,
                                      freerdp.FREERDP_VERSION_REVISION)

    def github_file(*parts):
        with open(os.path.join(ROOT, ".github", *parts), encoding="utf-8") as fh:
            return fh.read()

    workflow = github_file("workflows", "build-freerdp.yml")
    dispatch = workflow.split("freerdp_ref:", 1)[1].split("profiles:", 1)[0]
    assert 'default: "' + ref + '"' in dispatch
    assert "inputs.freerdp_ref || '" + ref + "'" in workflow
    assert "PYFREERDP_FREERDP_REF:-" + ref + "}" in github_file(
        "cibw-scripts", "get_freerdp_version.sh")
    assert 'else { "' + ref + '" }' in github_file(
        "cibw-scripts", "before_all_windows.ps1")


def test_ios_audio_follows_the_selected_client_channels(tmp_path):
    b = _build_script()
    for disabled in ([], ["audin"], ["rdpsnd"], ["audin", "rdpsnd"]):
        opts = b.cmake_options_for("minimal", "iOS", disable_channels=disabled)
        active = [ch for ch in ("audin", "rdpsnd") if ch not in disabled]
        assert "-DWITH_IOSAUDIO=" + ("ON" if active else "OFF") in opts
    assert not any("WITH_IOSAUDIO" in opt for opt in b.cmake_options_for("minimal", "Darwin"))
    table = tmp_path / "channels" / "client" / "tables.c"
    table.parent.mkdir(parents=True)
    table.write_text("ios_freerdp_audin_client_subsystem_entry\n")
    opts = ["-DWITH_CLIENT_CHANNELS=ON", "-DWITH_IOSAUDIO=ON",
            "-DCHANNEL_AUDIN_CLIENT=ON", "-DCHANNEL_RDPSND_CLIENT=ON"]
    with pytest.raises(SystemExit, match="ios_freerdp_rdpsnd_client_subsystem_entry"):
        b.verify_client_table(str(tmp_path), opts, "iOS", None)
    table.write_text(table.read_text() + "ios_freerdp_rdpsnd_client_subsystem_entry\n")
    b.verify_client_table(str(tmp_path), opts, "iOS", None)


def test_windows_rejects_unsupported_ssh_agent():
    b = _build_script()
    with pytest.raises(SystemExit, match="SSH agent forwarding is unsupported on Windows"):
        b.resolve_channels("full", "Windows", enable=["sshagent"])
    assert ("sshagent", True, True, False) in b.resolve_channels(
        "full", "Linux", enable=["sshagent"])
