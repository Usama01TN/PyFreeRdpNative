# Publishing

Two workflows; the second consumes the first.

## `build-freerdp.yml` — build, generate, package, release

Runs on push to `main`, on release, and manually. For the FreeRDP tag it is
given (default `3.35.1`) it:

1. builds the libraries for every desktop platform, Android ABI and iOS
   platform, in every `profile × edition` combination selected;
2. validates each build (loads cold, channels present, media backends work,
   executables run, Kerberos via SSPI);
3. **regenerates the bindings from the same FreeRDP checkout** and asserts the
   anchors (`rdpContext` layout, key ids, prototypes);
4. packages one wheel per platform **per variant** (`pyfreerdpnative`,
   `pyfreerdpnative-minimal`, `-ffmpeg`, …), audits the Linux ones with
   auditwheel, installs the x86-64 one in a clean venv and loads the library
   from it;
5. uploads every wheel and every library zip as its **own** artifact
   (named after the file), and — on `main`, on release, or with
   `publish_release` — attaches all of them to the rolling pre-release
   `freerdp-libs-<tag>` with permanent download URLs.

Useful dispatch inputs: `profiles`, `editions`, `mobile_apps`, `wheels`,
`ios_linkage`, `win_target`/`win_crt`/`win_toolset` (experimental legacy
Windows), `apk_abis`.

### Where things land

| Want | Where |
|---|---|
| a wheel for one platform | run → Artifacts → `pyfreerdpnative-0.3.0-py3-none-<tag>.whl` |
| raw libraries | run → Artifacts → `freerdp-<tag>-<platform>-<profile>-<edition>` (unzips to `_libs/`) |
| permanent links | Releases → `freerdp-libs-<tag>` |
| the summary table | run → Summary |

Artifacts expire after 30 days; release assets do not.

## `release.yml` — publish to (Test)PyPI

Manual. Give it the run id of a green `build-freerdp` run and a target index;
it downloads that run's `pyfreerdpnative*` artifacts, runs `twine check`, and
publishes with PyPI trusted publishing (configure the `testpypi` / `pypi`
environments in the repository settings; no API tokens are stored).

`packages` limits the upload to some variants, e.g. `pyfreerdpnative,pyfreerdpnative-minimal`.

Publish to TestPyPI first; `pip install --index-url https://test.pypi.org/simple/ pyfreerdpnative`
exercises the whole path.

## Publishing the x264 edition

Run **build-freerdp** manually with **editions** set to `media-gpl`.
For a review build leave `publish_release` unchecked. The default `all`
matrix and release builds continue to produce the original editions.

For local packaging, put the staged `_libs` inside a directory named
`artifacts/freerdp-3.35.1-<platform>-<profile>-media-gpl/`. Run
`python scripts/package_wheels.py artifacts/ --edition media-gpl --profile full -o dist/`
or use `--all-variants` to package both profiles together. The packager
keeps the generic source archive free of staged x264 binaries.

| Profile | Explicit `packages` selection for `release.yml` |
|---|---|
| full | `pyfreerdpnative-media-gpl` |
| minimal | `pyfreerdpnative-minimal-media-gpl` |

Leaving `packages` blank excludes both x264 wheels. Each includes the x264
and FFmpeg license files under `_libs` and the wheel's license directory.
Before distributing binaries, review [FFmpeg's license](https://ffmpeg.org/legal.html)
and [x264's terms](https://www.videolan.org/developers/x264.html), including
the source distribution requirements. Retain the matching source, patches
and build instructions for each release. The dependency pins are in
`scripts/build_deps.py` and the Windows baseline is in `scripts/vcpkg.json`.

## Version bumps

- For a FreeRDP update, set both the `freerdp_ref` input and the `FREERDP_REF`
  fallback in `build-freerdp.yml`. Match `DEFAULT_REF` in `scripts/build_freerdp.py`
  and the defaults in `.github/cibw-scripts/get_freerdp_version.sh` and
  `before_all_windows.ps1`. Regenerate the bindings from that tag using
  `scripts/gen_bindings.py` and run `pytest`. The installed wheel check compares
  the loaded library's version with the generated header version.
- The Python package version lives in `pyproject.toml` and is shared by all variants.
- Change `BUILD_SCRIPT_VERSION` in the three build scripts together with
  `--require-version` in both workflows. The packaging script has its own
  `PACKAGE_SCRIPT_VERSION`.

## Checklist before a release

- `ci.yml` green (bindings match the generator, tests pass on 3.8–3.14).
- `build-freerdp.yml` green for `profiles: both`, `editions: all`.
- Wheel summary shows one `installed wheel loads FreeRDP <tag>` line.
- `release.yml` to TestPyPI, install from there on one machine per OS.
