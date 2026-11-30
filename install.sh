#!/usr/bin/env bash
# fmdx-sdr installer — general-purpose, for your own machine and your own SDR.
# Builds the RTL-SDR Blog driver, SoapyRTLSDR and redsea/nrsc5 from source (so this
# works the same regardless of what your distro happens to package), installs
# everything else from your distro's own package manager where possible, and falls
# back to building anything that isn't available.
#
#   sudo ./install.sh
#
# Re-running upgrades in place and keeps config.toml and the log database.
set -uo pipefail

DEST=/opt/fmdx-sdr
VENDOR=$DEST/vendor
SRC=$VENDOR/src
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HERE/app"
FMDX_USER=${FMDX_USER:-fmdx}

say()  { printf '\n\033[1m== %s\033[0m\n' "$*"; }
ok()   { printf '  \033[32mok\033[0m    %s\n' "$*"; }
warn() { printf '  \033[33mwarn\033[0m  %s\n' "$*"; }
die()  { printf '  \033[31mfail\033[0m  %s\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root: sudo ./install.sh"
[ -d "$APP" ] || die "Can't find the app/ directory next to this script."

# ---------------------------------------------------------------- distro detection
. /etc/os-release 2>/dev/null || die "Can't read /etc/os-release — unsupported system."
PM=""
for c in apt dnf yum pacman zypper; do command -v "$c" >/dev/null 2>&1 && { PM=$c; break; }; done
[ -n "$PM" ] || die "No supported package manager found (looked for apt, dnf, yum, pacman, zypper)."
say "$PRETTY_NAME  (package manager: $PM)"

# PY_SOAPY: whether this distro's package manager is expected to provide a working
# `import SoapySDR` without us also building SoapySDR's own Python bindings.
# SoapySDR itself is never installed from the distro (see below) — it's always built from source,
# same as rtl-sdr-blog/SoapyRTLSDR/redsea/nrsc5, so there's exactly one copy of it on the system and
# nothing else can link against a different, conflicting version of it.
case "$PM" in
  apt)
    PKG_UPDATE="apt-get update -q"
    PKG_INSTALL="env DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends"
    PURGE_SOAPY="apt-get remove -y -q libsoapysdr-dev soapysdr-tools libsoapysdr0.8 python3-soapysdr"
    PKGS="python3 python3-pip python3-venv python3-dev python3-numpy python3-scipy python3-aiohttp
          libusb-1.0-0-dev libsndfile1-dev libfftw3-dev libopus0 git ca-certificates
          build-essential cmake pkg-config meson ninja-build autoconf automake libtool patch swig
          usbutils psmisc"
    ;;
  dnf|yum)
    PKG_UPDATE=":"
    PKG_INSTALL="$PM install -y"
    PURGE_SOAPY="$PM remove -y SoapySDR SoapySDR-devel python3-SoapySDR"
    PKGS="python3 python3-pip python3-devel python3-numpy python3-scipy python3-aiohttp
          libusbx-devel libsndfile-devel fftw-devel
          opus git ca-certificates gcc gcc-c++ make cmake pkgconf-pkg-config meson ninja-build
          autoconf automake libtool patch swig usbutils psmisc"
    ;;
  pacman)
    # -Syu, not just -Sy: Arch is rolling-release and explicitly unsupported if you sync the package
    # database without also upgrading (a "partial upgrade"), which can mix new and old package versions
    # incompatibly -- that's exactly what broke a GLIBC/python ABI match in testing.
    PKG_UPDATE="pacman -Syu --noconfirm"
    PKG_INSTALL="pacman -S --noconfirm --needed"
    PURGE_SOAPY="pacman -R --noconfirm soapysdr"
    PKGS="python python-pip python-numpy python-scipy python-aiohttp libusb libsndfile
          fftw opus git ca-certificates base-devel cmake pkgconf meson ninja
          autoconf automake libtool patch swig usbutils psmisc"
    ;;
  zypper)
    # "refresh" alone only updates repo metadata, not installed packages -- seen in testing to leave an
    # old libexpat1 in place that a newer python311 package expects updated, breaking pip at import time.
    # "update" actually applies pending package updates first, the same fix as pacman's -Syu above.
    # --allow-vendor-change: openSUSE Leap tracks SLE sources for many packages, and the fix for exactly
    # this libexpat mismatch came from the SLE update repo, not the originally-installed one's own vendor.
    PKG_UPDATE="zypper --non-interactive refresh && zypper --non-interactive update --allow-vendor-change"
    PKG_INSTALL="zypper --non-interactive install --no-recommends"
    PURGE_SOAPY="zypper --non-interactive remove soapysdr soapysdr-devel python3-soapysdr"
    # openSUSE Leap's plain "python3" is a legacy 3.6 track (EOL); numpy/aiohttp/pip/devel/tomli for the
    # actual interpreter this app needs live under the separately-versioned "python311-*" names instead.
    # python311-scipy doesn't exist under any name here -- that one falls through to the pip/venv
    # fallback below, which is fine.
    PKGS="python3 python311 python311-pip python311-devel python311-numpy python311-aiohttp python311-tomli
          libusb-1_0-devel libsndfile-devel fftw3-devel libopus0
          git ca-certificates gcc gcc-c++ make cmake pkgconf git-core meson ninja
          autoconf automake libtool patch swig usbutils psmisc"
    ;;
esac

say "installing packages (best effort — anything missing gets built from source below)"
$PKG_UPDATE || warn "package list refresh failed, continuing with what's cached"
# shellcheck disable=SC2086
$PKG_INSTALL $PKGS || warn "some packages failed to install; checked individually next"
$PURGE_SOAPY 2>/dev/null || true   # see note above PKGS: never coexist with a distro SoapySDR
ldconfig 2>/dev/null || true

PY=python3; command -v python3 >/dev/null || PY=python
# The bare "python3" isn't always the newest one installed -- some distros keep an old default around
# for system scripts (openSUSE Leap 15.6's is 3.6, EOL years ago, even with 3.11 installed alongside it
# for something else's sake) while this app needs at least 3.7 (asyncio.get_running_loop) and really
# wants 3.11+ (tomllib). Prefer the newest python3.X actually on PATH, whatever "python3" itself points to.
PY_VER_OK() { $1 -c 'import sys; sys.exit(0 if sys.version_info >= (3,8) else 1)' 2>/dev/null; }
if ! PY_VER_OK "$PY"; then
  for cand in python3.14 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
    if command -v "$cand" >/dev/null && PY_VER_OK "$cand"; then
      warn "default '$PY' is $($PY --version 2>&1 | awk '{print $2}'), too old (need 3.8+) -- using $cand instead"
      PY="$cand"
      break
    fi
  done
fi
PY_VER_OK "$PY" || die "no Python 3.8+ found (default '$PY' is too old, and no newer python3.X is on PATH)"

check_import() { $PY -c "import $1" >/dev/null 2>&1; }
check_lib()    { pkg-config --exists "$1" 2>/dev/null; }

say "verifying Python dependencies"
ensure_venv() {
  # --system-site-packages: a venv created here must still see whatever the loop below already found
  # via the system python (this never runs unless at least one module is missing from it), not just the
  # one module that triggered creating it -- a plain venv would otherwise quietly lose access to
  # everything that was already working.
  [ -d "$DEST/venv" ] || $PY -m venv --system-site-packages "$DEST/venv" 2>/dev/null
}
for mod in numpy scipy aiohttp; do
  if check_import "$mod"; then ok "$mod"
  else
    warn "$mod missing from the distro package; installing into a venv instead"
    ensure_venv || { $PY -m pip install --break-system-packages -q "$mod" || die "couldn't install $mod any way"; continue; }
    "$DEST/venv/bin/pip" install -q "$mod"
    PY="$DEST/venv/bin/python3"
  fi
done

# tomllib is stdlib on Python 3.11+ only; older interpreters (still the *default* python3 on some
# distros, e.g. openSUSE Leap 15.6 ships 3.6) need the "tomli" backport instead, which isn't reliably
# packaged under a consistent name everywhere -- same venv fallback as above rather than guess per distro.
if check_import "tomllib"; then
  ok "tomllib"
elif check_import "tomli"; then
  ok "tomli"
else
  warn "no tomllib/tomli on this Python; installing tomli into a venv instead"
  ensure_venv || { $PY -m pip install --break-system-packages -q tomli || die "couldn't install tomli any way"; }
  [ -x "$DEST/venv/bin/pip" ] && "$DEST/venv/bin/pip" install -q tomli
  PY="$DEST/venv/bin/python3"
fi

mkdir -p "$SRC" "$DEST/data"
fetch() { [ -d "$SRC/$2/.git" ] && git -C "$SRC/$2" pull -q --ff-only || git clone -q --depth 1 "$1" "$SRC/$2"; }

say "SoapySDR core + python bindings -> /usr/local (always built from source, never from $PM)"
command -v swig >/dev/null || die "need swig to build SoapySDR's python bindings and it's not installed"
fetch https://github.com/pothosware/SoapySDR SoapySDR-core
cmake -S "$SRC/SoapySDR-core" -B "$SRC/SoapySDR-core/build" -DCMAKE_INSTALL_PREFIX=/usr/local \
      -DPython3_EXECUTABLE="$(command -v "$PY")" \
      -DCMAKE_BUILD_TYPE=Release >/dev/null || die "SoapySDR core cmake configure failed"
# Pinning Python3_EXECUTABLE: cmake's own Python auto-detection could otherwise pick a *different*
# python3 than the one we just selected above (e.g. the system default instead of the newer one we
# switched to), building the SWIG binding for the wrong interpreter -- an ABI mismatch at import time.
cmake --build "$SRC/SoapySDR-core/build" -j"$(nproc)" >/dev/null || die "SoapySDR core build failed"
cmake --install "$SRC/SoapySDR-core/build" >/dev/null
ldconfig 2>/dev/null || true
# Not every distro's python includes /usr/local's site-packages on sys.path by default (Arch's doesn't;
# Debian/Fedora's does) -- find where cmake actually put the binding and export PYTHONPATH explicitly
# rather than assume. The systemd unit gets the same value below.
SOAPY_PY_DIR=$(dirname "$(find /usr/local -name 'SoapySDR.py' 2>/dev/null | head -1)")
if [ -n "$SOAPY_PY_DIR" ] && [ -d "$SOAPY_PY_DIR" ]; then
  export PYTHONPATH="$SOAPY_PY_DIR${PYTHONPATH:+:$PYTHONPATH}"
fi
check_import "SoapySDR" && ok "SoapySDR importable" || die "SoapySDR python bindings not importable after building from source"

# ---------------------------------------------------------------- RTL-SDR Blog driver (always from source)
say "RTL-SDR Blog driver -> $VENDOR  (adds V3/V4 bias-tee + direct sampling; distro rtl-sdr packages don't have this)"
fetch https://github.com/rtlsdrblog/rtl-sdr-blog rtl-sdr-blog
cmake -S "$SRC/rtl-sdr-blog" -B "$SRC/rtl-sdr-blog/build" -DCMAKE_INSTALL_PREFIX="$VENDOR" \
      -DINSTALL_UDEV_RULES=OFF -DDETACH_KERNEL_DRIVER=ON >/dev/null \
      || die "rtl-sdr-blog cmake configure failed"
cmake --build "$SRC/rtl-sdr-blog/build" -j"$(nproc)" >/dev/null || die "rtl-sdr-blog build failed"
cmake --install "$SRC/rtl-sdr-blog/build" >/dev/null
# Where cmake's GNUInstallDirs actually put it varies by distro (lib vs lib64) -- find out rather than
# assume, and use that same directory name ($VLIB) for every vendored build from here on.
RTLSDR_LIB=$(find "$VENDOR" -name 'librtlsdr.so' 2>/dev/null | head -1)
[ -n "$RTLSDR_LIB" ] || die "librtlsdr.so not found anywhere under $VENDOR after a successful-looking build"
VLIB=$(basename "$(dirname "$RTLSDR_LIB")")   # "lib" or "lib64"
ok "installed under $VENDOR/$VLIB"

say "SoapyRTLSDR -> $VENDOR, linked to that driver"
fetch https://github.com/pothosware/SoapyRTLSDR SoapyRTLSDR
PKG_CONFIG_PATH="$VENDOR/$VLIB/pkgconfig" cmake -S "$SRC/SoapyRTLSDR" -B "$SRC/SoapyRTLSDR/build" \
      -DCMAKE_INSTALL_PREFIX="$VENDOR" -DCMAKE_PREFIX_PATH="$VENDOR" \
      -DRTLSDR_INCLUDE_DIRS="$VENDOR/include" -DRTLSDR_LIBRARIES="$RTLSDR_LIB" \
      -DCMAKE_INSTALL_RPATH="$VENDOR/$VLIB" -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON >/dev/null \
      || die "SoapyRTLSDR cmake configure failed"
cmake --build "$SRC/SoapyRTLSDR/build" -j"$(nproc)" || die "SoapyRTLSDR build failed"
cmake --install "$SRC/SoapyRTLSDR/build" >/dev/null || die "SoapyRTLSDR install failed"
MODFILE=$(find "$VENDOR" -name 'librtlsdrSupport.so' 2>/dev/null | head -1)
[ -n "$MODFILE" ] || die "SoapyRTLSDR module (librtlsdrSupport.so) not found anywhere under $VENDOR after a successful-looking build"
MODDIR=$(dirname "$MODFILE")
if ldd "$MODFILE" | grep -q "$RTLSDR_LIB"; then
  ok "module links to the private driver"
else
  warn "module isn't linked to the private driver — check for a conflicting system soapysdr-module-rtlsdr"
fi

# ---------------------------------------------------------------- Airspy driver (R2/Mini; always from source)
# Built the same way as the RTL-SDR driver above, so an Airspy just works if device = "driver=airspy" is
# set in config.toml. Note: this has not yet been tested against real Airspy hardware.
say "Airspy driver -> $VENDOR  (R2/Mini; untested against real hardware so far)"
fetch https://github.com/airspy/airspyone_host airspyone_host
cmake -S "$SRC/airspyone_host" -B "$SRC/airspyone_host/build" -DCMAKE_INSTALL_PREFIX="$VENDOR" \
      -DINSTALL_UDEV_RULES=OFF >/dev/null \
      || die "airspyone_host cmake configure failed"
cmake --build "$SRC/airspyone_host/build" -j"$(nproc)" >/dev/null || die "airspyone_host build failed"
cmake --install "$SRC/airspyone_host/build" >/dev/null
AIRSPY_LIB=$(find "$VENDOR" -name 'libairspy.so' 2>/dev/null | head -1)
[ -n "$AIRSPY_LIB" ] || die "libairspy.so not found anywhere under $VENDOR after a successful-looking build"
ok "installed under $(dirname "$AIRSPY_LIB")"

say "SoapyAirspy -> $VENDOR, linked to that driver"
fetch https://github.com/pothosware/SoapyAirspy SoapyAirspy
PKG_CONFIG_PATH="$VENDOR/$VLIB/pkgconfig" cmake -S "$SRC/SoapyAirspy" -B "$SRC/SoapyAirspy/build" \
      -DCMAKE_INSTALL_PREFIX="$VENDOR" -DCMAKE_PREFIX_PATH="$VENDOR" \
      -DLIBAIRSPY_INCLUDE_DIR="$VENDOR/include/libairspy" -DLIBAIRSPY_LIBRARY="$AIRSPY_LIB" \
      -DCMAKE_INSTALL_RPATH="$VENDOR/$VLIB" -DCMAKE_BUILD_WITH_INSTALL_RPATH=ON >/dev/null \
      || die "SoapyAirspy cmake configure failed"
cmake --build "$SRC/SoapyAirspy/build" -j"$(nproc)" || die "SoapyAirspy build failed"
cmake --install "$SRC/SoapyAirspy/build" >/dev/null || die "SoapyAirspy install failed"
[ -n "$(find "$VENDOR" -name 'libairspySupport.so' 2>/dev/null | head -1)" ] \
  || die "SoapyAirspy module (libairspySupport.so) not found anywhere under $VENDOR after a successful-looking build"
ok "SoapyAirspy module installed"

say "liquid-dsp -> $VENDOR (redsea's RDS/MPX code needs its headers unconditionally -- it's not actually"
echo "   optional despite how redsea's own build describes it, so this isn't left to distro packaging)"
fetch https://github.com/jgaeddert/liquid-dsp liquid-dsp
( cd "$SRC/liquid-dsp" && ./bootstrap.sh >/dev/null 2>&1 \
      && ./configure --prefix="$VENDOR" >/dev/null \
      && make -j"$(nproc)" >/dev/null \
      && make install >/dev/null ) || die "liquid-dsp build failed"
# autotools installs to a plain lib/include under the prefix regardless of the distro's lib-vs-lib64
# convention (unlike the cmake-built pieces above), so it's always $VENDOR/lib here, not $VENDOR/$VLIB.

say "redsea (RDS decode) -> $VENDOR/bin"
[ -d "$SRC/redsea/.git" ] && git -C "$SRC/redsea" checkout -q -- . 2>/dev/null || true
fetch https://github.com/windytan/redsea redsea
for p in "$HERE"/patches/redsea-*.patch; do
  [ -f "$p" ] || continue
  if git -C "$SRC/redsea" apply --check "$p" 2>/dev/null; then git -C "$SRC/redsea" apply "$p"; echo "   applied $(basename "$p")"
  else echo "   note: $(basename "$p") no longer applies, skipped"; fi
done
rm -rf "$SRC/redsea/build"
# liquid is found via a plain compiler find_library, not pkg-config, so it needs CFLAGS/LDFLAGS, not
# PKG_CONFIG_PATH, to see our vendored copy.
( cd "$SRC/redsea" && CFLAGS="-I$VENDOR/include" CXXFLAGS="-I$VENDOR/include" LDFLAGS="-L$VENDOR/lib" \
      meson setup build --buildtype=release --prefix="$VENDOR" >/dev/null \
      && meson compile -C build >/dev/null ) || die "redsea build failed"
install -D -m 755 "$SRC/redsea/build/redsea" "$VENDOR/bin/redsea"
LD_LIBRARY_PATH="$VENDOR/$VLIB:$VENDOR/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" "$VENDOR/bin/redsea" --version \
  || warn "built redsea but it won't run here yet -- check LD_LIBRARY_PATH includes $VENDOR/lib (libliquid)"

say "nrsc5 (HD Radio decode) -> $VENDOR"
fetch https://github.com/theori-io/nrsc5 nrsc5
PKG_CONFIG_PATH="$VENDOR/$VLIB/pkgconfig" cmake -S "$SRC/nrsc5" -B "$SRC/nrsc5/build" -DCMAKE_INSTALL_PREFIX="$VENDOR" \
      -DCMAKE_PREFIX_PATH="$VENDOR" -DBUILD_CLI=OFF -DUSE_SSE=ON -DCMAKE_INSTALL_RPATH="$VENDOR/$VLIB" \
      -DCMAKE_EXE_LINKER_FLAGS="-L$VENDOR/$VLIB" -DCMAKE_SHARED_LINKER_FLAGS="-L$VENDOR/$VLIB" >/dev/null \
      || die "nrsc5 cmake configure failed"
# nrsc5's CMakeLists finds our vendored librtlsdr fine (via pkg-config) for its *headers*, but on some
# distros the resulting link line is a bare -lrtlsdr with no matching -L, since nrsc5 only consumes the
# plain library-name variable, not the directory one. The explicit linker flags above are the fix: they
# make -lrtlsdr resolve regardless of which pkg-config variable nrsc5's build happens to use. (The CLI is
# disabled, so the library never actually calls into rtlsdr at runtime -- this is purely to satisfy the
# link step.)
cmake --build "$SRC/nrsc5/build" -j"$(nproc)" || die "nrsc5 build failed"
cmake --install "$SRC/nrsc5/build" >/dev/null
install -D -m 644 "$SRC/nrsc5/support/nrsc5.py" "$VENDOR/lib/python/nrsc5.py"

say "fmdx-sdr app -> $DEST"
cp "$APP"/*.py "$APP/README.md" "$DEST"/
[ -f "$APP/ccc.c" ] && { cp "$APP/ccc.c" "$DEST"/; gcc -O2 -shared -fPIC -o "$DEST/libccc.so" "$DEST/ccc.c" -lm; ok "co-channel canceller compiled"; }
rm -rf "$DEST/static"; cp -r "$APP/static" "$DEST/static"
if [ ! -f "$DEST/config.toml" ]; then
  sed "s#^redsea = \"redsea\".*#redsea = \"$VENDOR/bin/redsea\"#" "$APP/config.example.toml" > "$DEST/config.toml"

  if [ -t 0 ] && [ -t 1 ]; then
    say "a few questions (press Enter to skip any of these and set it later in config.toml)"

    echo "  Receive location. Used for distance/bearing to stations and the propagation radar;"
    echo "  without it those just won't show anything."
    read -r -p "  Name for your location (e.g. \"Southeast Michigan\"): " ASK_NAME
    read -r -p "  Latitude  (decimal degrees, e.g. 42.33, south is negative): " ASK_LAT
    read -r -p "  Longitude (decimal degrees, e.g. -83.05, west is negative): " ASK_LON

    echo "  Admin password. Unlocks band scan, gain control, tuning lock and clearing the log for"
    echo "  whoever enters it on the page; anyone can still listen and tune without it. Leaving this"
    echo "  blank disables those admin functions for everyone until you set one in config.toml."
    read -r -s -p "  Admin password (hidden, blank to disable): " ASK_PASS; echo

    read -r -p "  Port to serve on [8073]: " ASK_PORT

    in_range() { awk -v v="$1" -v lo="$2" -v hi="$3" 'BEGIN{exit !(v>=lo && v<=hi)}'; }
    if [[ "$ASK_LAT" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] && in_range "$ASK_LAT" -90 90; then
      sed -i "s/^lat = .*/lat = $ASK_LAT/" "$DEST/config.toml"
    elif [ -n "$ASK_LAT" ]; then
      warn "'$ASK_LAT' doesn't look like a latitude, left at 0.0"
    fi
    if [[ "$ASK_LON" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] && in_range "$ASK_LON" -180 180; then
      sed -i "s/^lon = .*/lon = $ASK_LON/" "$DEST/config.toml"
    elif [ -n "$ASK_LON" ]; then
      warn "'$ASK_LON' doesn't look like a longitude, left at 0.0"
    fi
    [ -n "$ASK_NAME" ] && sed -i "s/^name = \"\"/name = \"$(printf '%s' "$ASK_NAME" | sed 's/[\&/]/\\&/g')\"/" "$DEST/config.toml"
    [ -n "$ASK_PASS" ] && sed -i "s/^admin_password = \"\"/admin_password = \"$(printf '%s' "$ASK_PASS" | sed 's/[\&/]/\\&/g')\"/" "$DEST/config.toml"
    if [ -n "$ASK_PORT" ]; then
      [[ "$ASK_PORT" =~ ^[0-9]+$ ]] && [ "$ASK_PORT" -ge 1 ] && [ "$ASK_PORT" -le 65535 ] \
        && sed -i "s/^port = .*/port = $ASK_PORT/" "$DEST/config.toml" \
        || warn "'$ASK_PORT' doesn't look like a port, left at 8073"
    fi
  else
    echo "   (not an interactive terminal — skipped the setup questions; edit config.toml directly)"
  fi

  echo "   wrote $DEST/config.toml"
fi

# ---------------------------------------------------------------- service user + device access
say "service user and USB access"
id "$FMDX_USER" >/dev/null 2>&1 || useradd --system --home "$DEST" --shell /usr/sbin/nologin "$FMDX_USER"
for g in plugdev dialout; do getent group "$g" >/dev/null && usermod -aG "$g" "$FMDX_USER"; done
chown -R "$FMDX_USER": "$DEST/data"
chown "$FMDX_USER": "$DEST/config.toml" 2>/dev/null; chmod 640 "$DEST/config.toml" 2>/dev/null

if mkdir -p /etc/udev/rules.d 2>/dev/null && cat > /etc/udev/rules.d/20-fmdx-sdr-rtlsdr.rules <<'EOF'
# RTL-SDR (RTL2832U-based dongles) — let the fmdx group access the device directly
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2832", GROUP="plugdev", MODE="0660"
SUBSYSTEM=="usb", ATTRS{idVendor}=="0bda", ATTRS{idProduct}=="2838", GROUP="plugdev", MODE="0660"
# Airspy (R2/Mini)
SUBSYSTEM=="usb", ATTRS{idVendor}=="1d50", ATTRS{idProduct}=="60a1", GROUP="plugdev", MODE="0660"
EOF
then
  udevadm control --reload-rules 2>/dev/null; udevadm trigger 2>/dev/null
  ok "udev rule installed for RTL-SDR (vendor:product 0bda:2832 / 0bda:2838) and Airspy (1d50:60a1)"
else
  warn "couldn't write a udev rule (no /etc/udev/rules.d here, e.g. a minimal container without udev)"
  warn "the RTL-SDR may only be accessible as root until you add device access some other way"
fi

if lsmod 2>/dev/null | grep -q dvb_usb_rtl28xxu; then
  warn "the kernel's own DVB driver (dvb_usb_rtl28xxu) has claimed the dongle; it conflicts with SDR use."
  warn "blacklist it: echo 'blacklist dvb_usb_rtl28xxu' > /etc/modprobe.d/blacklist-rtl.conf  (then reboot or unplug/replug)"
fi

# ---------------------------------------------------------------- systemd unit
if command -v systemctl >/dev/null 2>&1; then
  say "systemd service"
  PYBIN=$($PY -c "import sys; print(sys.executable)")
  cat > /etc/systemd/system/fmdx-sdr.service <<EOF
[Unit]
Description=fmdx-sdr web SDR receiver
After=network-online.target
Wants=network-online.target

[Service]
User=$FMDX_USER
WorkingDirectory=$DEST
Environment=SOAPY_SDR_PLUGIN_PATH=$MODDIR
Environment=LD_LIBRARY_PATH=$VENDOR/$VLIB:$VENDOR/lib
Environment=PATH=$VENDOR/bin:/usr/local/bin:/usr/bin:/bin
$([ -n "${SOAPY_PY_DIR:-}" ] && echo "Environment=PYTHONPATH=$SOAPY_PY_DIR")
Environment=OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
ExecStart=$PYBIN $DEST/server.py $DEST/config.toml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable fmdx-sdr >/dev/null 2>&1
  ok "fmdx-sdr.service installed and enabled (not started yet)"
else
  warn "no systemd found — run it by hand:"
  echo "    sudo -u $FMDX_USER env SOAPY_SDR_PLUGIN_PATH=$MODDIR LD_LIBRARY_PATH=$VENDOR/$VLIB:$VENDOR/lib PATH=$VENDOR/bin:\$PATH $PY $DEST/server.py $DEST/config.toml"
fi

echo
echo "Installed."
echo "  1. sudoedit $DEST/config.toml   (location.lat/lon, server.admin_password, server.port)"
echo "  2. plug in the RTL-SDR, then: sudo systemctl start fmdx-sdr"
echo "  3. open http://<this machine>:8073"
echo "  Logs: journalctl -fu fmdx-sdr"
