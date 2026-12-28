# fmdx-sdr

A multi-listener web SDR built for FM DXing. One RTL-SDR or Airspy (or any
SoapySDR device) feeds a browser UI with:

- A tuner-style display: frequency, PS (partial characters shown dim), PI, call letters, PTY, RadioText, TP/TA/MS, stereo, BLER and alternative frequencies (click to tune).
- Transmitter identification from the PI code. It uses the maps.fmdx.org database (US, Canada and the rest of the world), backed by the FCC FM Query, and shows city, ERP, distance and bearing.
- A DX log. A station is logged the first time its PI code is confirmed (received three times), and new logs from this session are highlighted. The log exports to CSV.
- An admin band scan. It sweeps 87.9–107.9 MHz in 2 MHz windows, skips empty channels, and waits on each active one for PI and PS.
- HD Radio details: station data, data services, and the traffic and weather-radar maps iHeart-style stations send (TTN and HERE formats), drawn on an OpenStreetMap base. RDS details include TMC traffic messages. Both panels appear once that data has been received on the tuned frequency.
- HD-adjacent cancelling: when an HD station 200 kHz away covers half the channel with its digital sideband, the sideband is decoded and subtracted (falling back to filtering to the clean half until it locks). Shown as "HD-adj cancelled/filtered".
- SCA subcarriers (67 and 92 kHz) are detected and can be listened to. Stereo blends toward mono as the signal gets noisy.
- A co-channel canceller (WFM). It removes the strongest station on a channel so the weaker one underneath can be heard and its RDS decoded. It works when the two are roughly 3–20 dB apart, shows the measured D/U, and flags candidate channels for it with a live CCI indicator even before it's turned on.
- An adaptive IF-bandwidth filter (WFM). Continuously compares the tuned channel's own level against a neighbor channel's reach into it; narrows (110–200 kHz, in the filter's existing steps) only once that reach is real, and widens back out once it clears.
- A propagation radar: live tropo and sporadic-E paths (vhf.dxview.org, FMLIST, the DXHeat DX cluster) as color-coded compass rays with hover detail, plus an estimated North American MUF.
- An idle band scan: sweeps the whole band when nobody's listening, dwelling longer on promising channels and trying the co-channel canceller on the ones it might help. Runnable on demand and configurable (dwell times, whether to record new catches) from the admin panel.
- Self-calibration: periodically retunes to NWS weather radio, an exactly-known frequency, to measure and correct the tuner's PPM drift, only while idle.
- A gain optimizer: steps the RF gain through its range and keeps whichever gives the best live-measured SNR on the tuned channel.
- Noise reduction: rolls off the treble as the signal weakens (FM hiss is mostly treble), widening back out once the signal is clean.
- A waterfall and spectrum you can click or scroll to tune anywhere the SDR reaches, in WFM, NFM, AM, USB or LSB.
- Shared-tuner etiquette: a listener count, chat, a tuning lock and an admin sign-in.

Audio goes to browsers as Opus (about 96 kbps per listener), with 16-bit PCM as a fallback for browsers without WebCodecs.

## Hardware

The receiver talks to hardware through SoapySDR rather than directly to one
chipset. `install.sh` (and the Windows installer) build drivers for:

- **RTL-SDR** — the proven path; an RTL-SDR Blog V3/V4 or any RTL2832U dongle.
- **Airspy** (R2/Mini) — newer, build-verified on both Linux and Windows but not
  yet run against real hardware. `device = "driver=airspy"` in `config.toml`.

SDRplay, HackRF, and other SoapySDR-supported hardware aren't built yet — nothing
architectural stops them, SoapySDR already has driver modules for them, it's just
not wired into the installer. A PR adding one would mostly mean copying the
Airspy build steps in `install.sh` for the new driver.

## Trying it without hardware

Set `source = "synthetic"` in `config.toml`. You get a fake band: three stereo FM stations carrying real RDS (one with a Canadian-style PI), a mono station, a NOAA-style NFM carrier at 162.55 MHz and an AM carrier at 1 MHz.

The synthetic band loops every 2 seconds, so redsea loses a few groups at each loop point. That's a quirk of the test signal only.

You can also replay a recording with `source = "file"`. `rtl_sdr -f 98e6 -s 2.4e6 fm.cu8` makes one.

## Public access

Put it behind nginx or Caddy with WebSocket upgrade enabled on `/ws`, and set `admin_password`. With `[policy] tune = "admin"`, listeners can only listen. Otherwise anyone can tune unless an admin locks tuning.

## How it fits together

```
SoapySDR 2.4 MS/s ──┬─ FFT (2048 pt, 10 fps) ───────────────────────────► waterfall
                    └─ NCO → ÷10 FIR → 240 kHz channel → FM discriminator → MPX
                                                                             ├─ redsea (-u RBDS) → RDS JSON → PI confirm → TX lookup → log
                                                                             └─ pilot recovery → stereo decode → 75 µs de-emphasis → Opus
```

| File | What it does |
| --- | --- |
| `receiver.py` | DSP thread: tuning, the window and DC-spike avoidance, demodulators, meter |
| `sources.py` | The SoapySDR / file / synthetic IQ sources |
| `dsp.py` | Streaming filters, decimators, FM/AM/SSB demodulators and the stereo decoder |
| `rds.py` | redsea subprocess (restarted on every retune) and RDS state |
| `dxdb.py` | PI → call letters, maps.fmdx.org and FCC import, transmitter scoring, the log |
| `server.py` | aiohttp server, WebSocket hub, admin, band scan |
| `hdradio.py` | nrsc5 binding and HD Radio station/data-service state |
| `hdcancel.py` | Adjacent HD sideband canceller: OFDM demodulation, regeneration and subtraction at the channel rate |
| `ccc.c` | Co-channel canceller core (Viterbi phase tracking), built to `libccc.so` by the installer |
| `audio.py` | ctypes binding to libopus, so no Python Opus package is needed |

The transmitter database refreshes weekly. Admins can also force a refresh from the UI.

When several transmitters share a PI and frequency, they're narrowed by PS match and then ranked by ERP against distance. That's the same approach FM-DX Webserver uses.

## Notes and limits

- **RTL-SDR window.** An RTL-SDR shows about 2.4 MHz at a time. Tuning outside the window moves it, and the tuned channel is kept 250 kHz off centre to avoid the DC spike.
- **Dynamic range.** An 8-bit RTL-SDR overloads easily next to strong locals. An FM band-stop filter for locals, or a 12/14-bit SDR (Airspy, SDRplay), helps a lot.
- **US call letters** come from the PI code (RBDS). Canadian PIs don't encode calls, so they rely on the transmitter database.
- **CPU.** About a third of one core on a modern x86 machine at 2.4 MS/s.
- **No hot-replug.** Unplugging and replugging the SDR while the server is running leaves it holding a stale device handle; restart the service/process to pick the device back up. This applies on both Linux and Windows and isn't specific to either driver.

## Replacing an existing GlobalTuners/uRadioServer install (optional)

If you're dropping this into a box that already runs GlobalTuners' uRadioServer
with the same RTL-SDR passthrough, `install.sh` won't touch librtlsdr0 or the
existing service — it builds its own driver copy under `/opt/fmdx-sdr/vendor` and
only points the new `fmdx-sdr` service at that. You'll still need to stop whichever
one isn't in use yourself so they don't fight over the dongle.
