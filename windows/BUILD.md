# Building the Windows installer

The Windows installer bundles a portable Python plus every native dependency,
cross-compiled from the same unmodified upstream source `install.sh` builds on
Linux (see `../THIRD-PARTY.md`), so it behaves the same on both platforms.
Everything below runs on Linux, cross-compiling for Windows with mingw-w64 — no
Windows machine needed to build it, only to run it.

This isn't wired up as a single push-button script yet (a good first contribution
if you want one). What follows is the exact pipeline used to produce the installer.

## Toolchain

```
apt install mingw-w64 cmake meson ninja-build nsis wine pkg-config git
```

`mingw-toolchain.cmake` (for CMake projects) and `meson-mingw-cross.ini` (for Meson
ones, e.g. redsea) in this directory are the cross-compile config files; both
statically link the mingw runtime (libgcc/libstdc++/libwinpthread) into every
produced DLL/EXE so nothing extra needs to ship alongside them. Point both at a
`VENDOR` directory you create (e.g. `./vendor`) via `CMAKE_INSTALL_PREFIX` /
`CMAKE_PREFIX_PATH` / `sys_root` / `pkg_config_libdir` — everything installs there
and later steps find earlier ones through it.

## Native dependencies, in build order

Each one is a plain `git clone --depth 1 <repo>`, then:

1. **libusb** — `cmake -DCMAKE_TOOLCHAIN_FILE=mingw-toolchain.cmake -DCMAKE_INSTALL_PREFIX=$VENDOR` (autotools also works; CMake is simpler to cross-compile). https://github.com/libusb/libusb
2. **SoapySDR core** — same pattern, `-DCMAKE_PREFIX_PATH=$VENDOR`. https://github.com/pothosware/SoapySDR
3. **RTL-SDR Blog driver** — `-DINSTALL_UDEV_RULES=OFF -DDETACH_KERNEL_DRIVER=ON`. https://github.com/rtlsdrblog/rtl-sdr-blog
4. **SoapyRTLSDR** — needs `PKG_CONFIG_PATH=$VENDOR/lib/pkgconfig` so it finds the driver above via pkg-config. https://github.com/pothosware/SoapyRTLSDR
5. **airspyone_host (libairspy)** — `-DINSTALL_UDEV_RULES=OFF`. https://github.com/airspy/airspyone_host
6. **SoapyAirspy** — same `PKG_CONFIG_PATH` trick against libairspy's `.pc` file. https://github.com/pothosware/SoapyAirspy
7. **liquid-dsp** — autotools: `./bootstrap.sh && ./configure --host=x86_64-w64-mingw32 --prefix=$VENDOR && make install`. https://github.com/jgaeddert/liquid-dsp
8. **redsea** — Meson, cross file `meson-mingw-cross.ini`, with `CFLAGS/CXXFLAGS=-I$VENDOR/include` and `LDFLAGS=-L$VENDOR/lib` so it sees liquid-dsp (it's found via a plain compiler search, not pkg-config). https://github.com/windytan/redsea — this repo's own `patches/` directory, if present, has small local fixes to apply with `git apply` before building.
9. **Opus** — `./autogen.sh && ./configure --host=x86_64-w64-mingw32 --prefix=$VENDOR`. https://github.com/xiph/opus
10. **nrsc5** — CMake, `-DBUILD_CLI=OFF -DUSE_SSE=ON`. Its own `CMakeLists.txt` fetches FAAD2 (https://github.com/knik0/faad2) and applies `nrsc5/support/faad2-hdc-support.patch` automatically when `USE_FAAD2=ON` (the default) — that's where the GPL FAAD2/HDC code in `libnrsc5.dll` comes from. https://github.com/theori-io/nrsc5

Every produced DLL should statically link the mingw runtime and nothing else
stray — check with `x86_64-w64-mingw32-objdump -p somelib.dll | grep "DLL Name"`
and confirm only Windows system DLLs and your own other vendored DLLs show up.
`CMAKE_MODULE_LINKER_FLAGS` needs the same static-link flags as
`CMAKE_SHARED_LINKER_FLAGS` in `mingw-toolchain.cmake` — SoapySDR driver modules and
Python extension modules are a separate CMake target type (`MODULE`) from `SHARED`,
with their own linker-flags variable, easy to miss.

You can sanity-check a cross-compiled SoapySDR module without a Windows machine at
all: `wine SoapySDRUtil.exe --info` (loading `vendor/bin/SoapySDRUtil.exe` with
`SOAPY_SDR_PLUGIN_PATH` pointed at your modules directory) should list every driver
you built as an "Available factory," and `--probe="driver=airspy"` (or `rtlsdr`)
with nothing plugged in should fail gracefully ("Unable to open ... device"), not
crash.

## Python

A portable embeddable Python build goes under `python/` in the install payload.
Its `python3xx._pth` file puts Python into isolated-path mode — note that this
**suppresses the normal automatic addition of the running script's own directory to
`sys.path`**, so the app's own directory (`..\app` relative to `python.exe`) has to
be listed in `_pth` explicitly, or local imports like `import audio` fail even
though the file is right there.

Pure-Python dependencies (`numpy`, `scipy`, `aiohttp`, etc.) are prebuilt
`win_amd64`/`cp3xx` wheels from PyPI — `pip download <pkg> --platform win_amd64
--python-version 3xx --implementation cp --abi cp3xx --only-binary=:all:` — then
extracted directly into the embedded Python's `Lib/site-packages`. Check each
package's own `*.dist-info/METADATA` `Requires-Dist` lines for transitive
dependencies before assuming the set is complete — `typing_extensions` is the one
this project's own history caught (needed by `aiohttp`/`aiosignal` on Python <3.13,
easy to miss when hand-picking wheels instead of using a full `pip install -r`).

SoapySDR's own Python bindings (`_SoapySDR.pyd`) aren't a separate pip package —
they're built as part of the SoapySDR core build above
(`-DPYTHON_EXECUTABLE=... -DPYTHON3_INCLUDE_DIR=...` pointed at the embeddable
Python's headers).

## Packaging layout

The installer lays out `app/` (this project's own Python source) and `vendor/`
(everything above) and `python/` as siblings under the install root — note that
this is **not** the same layout `install.sh` uses on Linux, where `vendor/` sits
directly next to the app files rather than next to their parent. Code that
constructs a path like `vendor/lib/python` relative to its own file has to probe
both layouts (see `hdradio.py`'s `_HERE` / `os.path.dirname(_HERE)` loop) to stay
identical source on both platforms.

## The installer itself

`fmdx-sdr-installer.nsi` (NSIS) packages the whole tree, installs to
`Program Files`, registers an uninstaller, and adds Start Menu shortcuts for setup,
run, and uninstall. Build with `makensis fmdx-sdr-installer.nsi`.
