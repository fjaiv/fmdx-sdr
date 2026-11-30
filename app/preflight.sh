#!/usr/bin/env bash
# fmdx-sdr preflight: inspects this container and changes nothing.
# Run as root:  sudo ./preflight.sh
set -uo pipefail

ok()   { printf '  \033[32mok\033[0m    %s\n' "$*"; }
warn() { printf '  \033[33mwarn\033[0m  %s\n' "$*"; }
bad()  { printf '  \033[31mfix\033[0m   %s\n' "$*"; }
hdr()  { printf '\n\033[1m%s\033[0m\n' "$*"; }

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo ./preflight.sh) so process and device details are visible."; exit 1; }

hdr "System"
. /etc/os-release 2>/dev/null
echo "  $PRETTY_NAME, kernel $(uname -r), $(nproc) CPU"
case "${ID:-}-${VERSION_ID:-}" in
  ubuntu-22.04|ubuntu-24.04|debian-12|debian-11) ok "supported distro" ;;
  *) warn "untested distro; install.sh targets Ubuntu 22.04/24.04 and Debian 11/12" ;;
esac
echo "  virtualization: $(systemd-detect-virt 2>/dev/null || echo unknown)"
PY=$(command -v python3 || true)
if [ -n "$PY" ]; then
  echo "  $($PY --version)"
  for m in numpy scipy aiohttp SoapySDR; do
    if $PY -c "import $m" 2>/dev/null; then ok "python module $m ($($PY -c "import $m;print(getattr($m,'__version__','') or '')" 2>/dev/null))"
    else warn "python module $m missing (install.sh adds it)"; fi
  done
  $PY -c "import tomllib" 2>/dev/null || $PY -c "import tomli" 2>/dev/null || $PY -c "import toml" 2>/dev/null \
    && ok "TOML reader available" || warn "no TOML reader (install.sh adds python3-tomli)"
else
  bad "python3 not installed"
fi

hdr "GlobalTuners"
GT_FOUND=0
UNITS=$(systemctl list-unit-files --no-legend 2>/dev/null | awk '{print $1}' | grep -iE 'uradio|globaltun|gtserver' || true)
for u in $UNITS; do
  GT_FOUND=1
  echo "  systemd unit: $u  ($(systemctl is-active "$u" 2>/dev/null), $(systemctl is-enabled "$u" 2>/dev/null))"
done
PIDS=$(pgrep -f -i 'uradio|globaltuner' || true)
for p in $PIDS; do
  [ "$p" = "$$" ] && continue
  GT_FOUND=1
  echo "  process $p  user=$(ps -o user= -p "$p")"
  echo "    cmd: $(tr '\0' ' ' < /proc/$p/cmdline)"
  echo "    cwd: $(readlink /proc/$p/cwd)"
  par=$(ps -o ppid= -p "$p" | tr -d ' '); echo "    parent: $(ps -o comm= -p "$par" 2>/dev/null) ($par)"
done
[ $GT_FOUND -eq 1 ] && ok "GlobalTuners found; fmdx-switch can stop and restart it" || warn "no GlobalTuners unit or process found (stopped already, or a different name)"
STARTUP=$( (crontab -l 2>/dev/null; for f in /var/spool/cron/crontabs/*; do cat "$f" 2>/dev/null; done; cat /etc/rc.local 2>/dev/null; cat /etc/crontab 2>/dev/null) | grep -iE 'uradio|globaltun|mono' || true)
[ -n "$STARTUP" ] && { warn "GlobalTuners is also started from cron/rc.local (fmdx-switch pauses user-crontab lines; /etc/crontab and rc.local you must edit yourself):"; echo "$STARTUP" | sed 's/^/      /'; }
if command -v ss >/dev/null; then
  echo "  listening TCP ports:"
  ss -ltnpH 2>/dev/null | awk '{print "      " $4 "  " $6}'
fi

hdr "RTL-SDR"
if command -v lsusb >/dev/null; then
  DEVS=$(lsusb | grep -iE '0bda:2838|0bda:2832|rtl' || true)
  if [ -n "$DEVS" ]; then
    echo "$DEVS" | while read -r line; do
      ok "$line"
      bus=$(echo "$line" | awk '{print $2}'); dev=$(echo "$line" | awk '{print $4}' | tr -d ':')
      node=/dev/bus/usb/$bus/$dev
      echo "      node $node: $(stat -c '%A %U:%G' "$node" 2>/dev/null || echo 'missing (check lxc.mount.entry)')"
      holders=$(for f in /proc/[0-9]*/fd/*; do [ "$(readlink "$f" 2>/dev/null)" = "$node" ] && echo "${f#/proc/}"; done | cut -d/ -f1 | sort -u)
      for h in $holders; do echo "      in use by pid $h ($(ps -o comm= -p "$h"))"; done
      [ -z "$holders" ] && echo "      not currently open"
    done
  else
    bad "no RTL-SDR on the USB bus (check the container's USB passthrough)"
  fi
else
  warn "lsusb not installed (apt install usbutils)"
fi
ldconfig -p | grep -i rtlsdr | sed 's/^/  system lib: /'
[ -e /opt/fmdx-sdr/vendor/lib/librtlsdr.so ] && ok "fmdx-sdr's private RTL-SDR Blog driver is installed"
lsmod 2>/dev/null | grep -q dvb_usb_rtl28xxu && bad "DVB kernel driver loaded; blacklist dvb_usb_rtl28xxu on the Proxmox host"

hdr "fmdx-sdr"
[ -d /opt/fmdx-sdr ] && ok "installed in /opt/fmdx-sdr" || echo "  not installed yet"
command -v redsea >/dev/null && ok "redsea on PATH: $(redsea --version 2>&1 | head -1)"
[ -x /opt/fmdx-sdr/vendor/bin/redsea ] && ok "redsea: $(/opt/fmdx-sdr/vendor/bin/redsea --version 2>&1 | head -1)"
ldconfig -p | grep -q libopus.so.0 && ok "libopus present" || warn "libopus missing (install.sh adds libopus0)"
if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE '[:.]8073$'; then warn "port 8073 is in use; change [server] port in config.toml"; else ok "port 8073 free"; fi
systemctl is-active fmdx-sdr >/dev/null 2>&1 && ok "fmdx-sdr service running" || true
echo
