# Third-party software

fmdx-sdr talks to hardware and decodes signals through a handful of other open-source
projects, built from their own unmodified (or, in one case, openly-patched) upstream
source rather than vendored as binaries in this repo. `install.sh` builds the native
ones on the machine you run it on; `windows/BUILD.md` documents the equivalent
cross-compile for the Windows installer. This file lists what's used and under what
license, including — because the Windows build ships the resulting binaries — the
two GPL components that make GPLv3 the right license for this project as a whole
(see `LICENSE`).

| Project | What it's for | License | Source |
| --- | --- | --- | --- |
| RTL-SDR Blog driver | RTL-SDR hardware access (adds V4 support over stock librtlsdr) | GPLv2 | https://github.com/rtlsdrblog/rtl-sdr-blog |
| SoapyRTLSDR | SoapySDR module for RTL-SDR | MIT | https://github.com/pothosware/SoapyRTLSDR |
| airspyone_host (libairspy) | Airspy R2/Mini hardware access | BSD-3-Clause | https://github.com/airspy/airspyone_host |
| SoapyAirspy | SoapySDR module for Airspy | MIT | https://github.com/pothosware/SoapyAirspy |
| SoapySDR | Hardware-abstraction layer the receiver talks to instead of any one chipset | Boost Software License 1.0 | https://github.com/pothosware/SoapySDR |
| redsea | RDS/RBDS decoding from the demodulated MPX signal | MIT | https://github.com/windytan/redsea |
| nrsc5 | HD Radio (NRSC-5) demodulation and decoding | **GPLv3** | https://github.com/theori-io/nrsc5 |
| FAAD2 (+ HDC patch) | AAC/HDC audio decoding inside nrsc5 | **GPL** (dual-licensed; commercial licensing available from the authors) | https://github.com/knik0/faad2 — HDC support via a patch nrsc5 carries at `support/faad2-hdc-support.patch` |
| liquid-dsp | DSP primitives redsea's RDS/MPX code needs | MIT | https://github.com/jgaeddert/liquid-dsp |
| Opus | Listener audio codec | BSD-3-Clause (royalty-free by design, no known essential patent claims) | https://github.com/xiph/opus |
| libusb | USB access underneath the RTL-SDR and Airspy drivers | LGPL-2.1 | https://github.com/libusb/libusb |
| NumPy, SciPy, aiohttp, and other Python packages | DSP math, the web server | Each under its own OSI license (BSD/Apache-2.0/MIT) | PyPI |
| Barlow (font) | UI typeface | SIL Open Font License 1.1 | `app/static/fonts/Barlow-LICENSE.txt` |
| DSEG (font) | Seven/fourteen-segment display typeface | SIL Open Font License 1.1 | `app/static/fonts/DSEG-LICENSE.txt` |

## Why this matters for the license on top

nrsc5 (GPLv3) statically links FAAD2 — including the HDC decoding patch — and the
Windows installer ships the resulting `libnrsc5.dll` as a compiled binary, not
something built on the end user's machine. That's a combined/derivative work under
the GPL, so that DLL, and the corresponding source for it, has to stay available
under GPL terms. This repository *is* that corresponding source: everything needed
to reproduce it — pinned upstream commits and the exact build commands — is in
`install.sh` (Linux) and `windows/BUILD.md` (Windows).

The RTL-SDR Blog driver (GPLv2) is in the same position on Windows, where
`librtlsdr.dll` is shipped precompiled; on Linux, `install.sh` builds it from source
on your own machine, so no binary-distribution obligation arises there at all.

Because of those two GPL dependencies, this project's own original code (`app/`,
`install.sh`, the files under `windows/`) is licensed GPLv3 as well, matching
nrsc5's own license — not something more permissive that would be misleading once
sitting next to statically-linked GPL binaries.

## A note on HD Radio (NRSC-5) decoding

"HD Radio" and "NRSC-5" are trademarks of their respective owners; nothing here is
affiliated with or endorsed by them. nrsc5 decodes an unencrypted over-the-air
broadcast signal — there's no access control being circumvented — and has operated
as a public open-source project for roughly a decade without incident. Using it as
an unmodified upstream dependency doesn't change that picture.
