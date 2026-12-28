# fmdx-sdr

A multi-listener web SDR built for FM DXing — tune, log, and share one RTL-SDR or
Airspy dongle with a browser full of listeners. RDS/RBDS decode, HD Radio (NRSC-5)
decode and data services, a co-channel canceller, HD-adjacent sideband cancelling,
an adaptive IF-bandwidth filter, a tropo/sporadic-E propagation radar, an idle-time
band scan, a waterfall, and a DX log with transmitter lookup by PI code.

See [`app/README.md`](app/README.md) for the full feature list, how it fits
together, and its known limits.

## Install

**Linux** (Ubuntu/Debian, Fedora/RHEL, Arch, openSUSE):

```bash
git clone https://github.com/fjaiv/fmdx-sdr.git
cd fmdx-sdr
sudo ./install.sh
```

Builds the RTL-SDR and Airspy drivers, SoapySDR, redsea, and nrsc5 from source
(so it behaves the same regardless of what your distro packages), installs
everything else from your distro's package manager where it can, installs a
`fmdx-sdr` systemd service (not started), and writes `config.toml` from the
example. Plug in your dongle, `sudo systemctl start fmdx-sdr`, open
`http://<that machine>:8073`. Safe to re-run to upgrade in place.

**Windows**: grab `fmdx-sdr-installer.exe` from the
[latest release](https://github.com/fjaiv/fmdx-sdr/releases/latest), or build your
own with [`windows/BUILD.md`](windows/BUILD.md) — it bundles a portable Python and
every native dependency, cross-compiled from the exact same upstream source as the
Linux build, nothing prebuilt from elsewhere.

**No hardware yet?** Set `source = "synthetic"` in `config.toml` for a fake band to
try the whole UI against.

## Status

RTL-SDR is the proven path. Airspy (R2/Mini) support is new — it builds cleanly
and loads correctly on both platforms with no device attached, but hasn't yet been
run against real Airspy hardware. If you have one, testing reports (and fixes) are
very welcome.

## Contributing

Issues, feature requests, and pull requests are all welcome — including forks that
go a different direction entirely. A few starting points if you're looking for one:
SDRplay or HackRF support (same shape as the Airspy build steps in `install.sh`),
hot-replug recovery when a dongle is unplugged and replugged while the server is
running, or a single push-button script for the Windows cross-compile described in
`windows/BUILD.md`.

## License

GPLv3 (see [`LICENSE`](LICENSE)). This project links against GPL-licensed nrsc5
and FAAD2/HDC on Windows, so this license is the honest one for the whole thing —
see [`THIRD-PARTY.md`](THIRD-PARTY.md) for what's bundled, under what license, and
why.
