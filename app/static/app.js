"use strict";
// fmdx-sdr client

const $ = (id) => document.getElementById(id);
const S = {
  hello: null, state: null, rds: {}, tx: null, fs: 2400000, fftFloor: -130,
  band: { start: 87.9, stop: 107.9, step: 0.2 }, modes: {},
  log: new Map(), sessionStart: Date.now() / 1000, admin: false, codec: "pcm",
  specAvg: null, lastFft: null, hd: null, program: null, overrides: [],
  showSpec: true, showWf: true,
  notifications: [], notifUnseen: 0,
};
let ws = null;

// ------------------------------------------------------------- helpers
function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }
function toast(msg, ms = 3500, keep = true) {
  const t = $("toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), ms);
  if (!keep) return;
  // every other toast also lands in the notifications dropdown, kept only for this page load (no
  // localStorage): a toast is easy to miss, this is somewhere to check back. The gain optimizer's
  // result is excluded -- it's run often enough while tuning that it'd just be noise in there
  S.notifications.unshift({ msg, t: Date.now() });
  S.notifications.length = Math.min(S.notifications.length, 50);
  if ($("notifPanel").hidden) { S.notifUnseen++; renderNotifBadge(); }
  else renderNotifList();
}
function renderNotifBadge() {
  const n = $("notifCount");
  n.hidden = !S.notifUnseen;
  n.textContent = S.notifUnseen > 99 ? "99+" : S.notifUnseen;
}
function renderNotifList() {
  const list = $("notifList"); list.innerHTML = "";
  for (const n of S.notifications) {
    const row = document.createElement("div"); row.className = "notifrow";
    const time = document.createElement("span"); time.className = "notiftime";
    time.textContent = new Date(n.t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const msg = document.createElement("span"); msg.className = "notifmsg"; msg.textContent = n.msg;
    row.append(time, msg); list.appendChild(row);
  }
  $("notifEmpty").hidden = S.notifications.length > 0;
}
$("notifBtn").onclick = (e) => {
  e.stopPropagation();
  const opening = $("notifPanel").hidden;
  $("notifPanel").hidden = !opening;
  $("notifBtn").setAttribute("aria-expanded", opening);
  if (opening) { renderNotifList(); S.notifUnseen = 0; renderNotifBadge(); }
};
$("notifClear").onclick = (e) => { e.stopPropagation(); S.notifications = []; renderNotifList(); };
document.addEventListener("click", (e) => {
  if (!$("notifPanel").hidden && e.target !== $("notifBtn") && !$("notifPanel").contains(e.target)) {
    $("notifPanel").hidden = true; $("notifBtn").setAttribute("aria-expanded", "false");
  }
});
function fmtMHz(hz, dp = 3) { return (hz / 1e6).toFixed(dp); }
function segFreq(hz) {
  const s = (hz / 1e6).toFixed(3);
  return s.padStart(8, "!");                    // "!" is a blank digit cell in DSEG fonts
}
function segText(s, n) { return (s || "").toUpperCase().padEnd(n, " ").slice(0, n).replace(/ /g, "!"); }
function store(k, v) { try { localStorage.setItem(k, v); } catch (e) {} }
function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }

// ------------------------------------------------------------- audio
const Audio = {
  ctx: null, gain: null, next: 0, decoder: null, ts: 0, playing: false,
  // auto: started by the page rather than the Start button. Browsers may hold a page's audio until the
  // listener interacts with it; then the first click or key press anywhere lets it play.
  start(auto = false) {
    if (this.playing) { this.stop(); store("audioOff", "1"); return; }
    if (!auto) store("audioOff", "0");
    this.ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
    this.gain = this.ctx.createGain(); this.gain.gain.value = 1.0;       // always full volume
    this.gain.connect(this.ctx.destination);
    if (S.codec === "opus") {
      this.decoder = new AudioDecoder({
        output: (ad) => {
          const n = ad.numberOfFrames, l = new Float32Array(n), r = new Float32Array(n);
          ad.copyTo(l, { planeIndex: 0, format: "f32-planar" });
          ad.copyTo(r, { planeIndex: ad.numberOfChannels > 1 ? 1 : 0, format: "f32-planar" });
          ad.close(); this.play(l, r);
        },
        error: (e) => console.warn("opus", e),
      });
      this.decoder.configure({ codec: "opus", sampleRate: 48000, numberOfChannels: 2 });
    }
    this.playing = true; this.next = 0;
    this.ctx.onstatechange = () => this.label();
    this.ctx.resume().catch(() => {});        // don't await: a blocked resume just stays pending
    if (this.ctx.state !== "running") {
      const kick = (e) => {
        if (e.target && e.target.closest && e.target.closest("#play")) return;   // the button handles itself
        if (this.ctx) this.ctx.resume().catch(() => {});
        this.unkick();
      };
      document.addEventListener("pointerdown", kick, true);
      document.addEventListener("keydown", kick, true);
      this._kick = kick;
    }
    this.label();
  },
  unkick() {
    if (!this._kick) return;
    document.removeEventListener("pointerdown", this._kick, true);
    document.removeEventListener("keydown", this._kick, true);
    this._kick = null;
  },
  blocked() { return this.playing && this.ctx && this.ctx.state !== "running"; },
  label() {
    $("play").textContent = !this.playing ? "Start audio" : this.blocked() ? "Click to start audio" : "Stop audio";
    $("play").classList.toggle("waiting", !!this.blocked());
  },
  stop() {
    this.playing = false;
    this.unkick();
    try { this.decoder && this.decoder.close(); } catch (e) {}
    this.decoder = null;
    this.ctx && this.ctx.close(); this.ctx = null;
    this.label();
  },
  opus(bytes) {
    if (!this.playing || !this.decoder || this.decoder.state !== "configured") return;
    this.decoder.decode(new EncodedAudioChunk({ type: "key", timestamp: this.ts, data: bytes }));
    this.ts += 20000;
  },
  pcm(buf) {
    if (!this.playing) return;
    const i = new Int16Array(buf), n = i.length >> 1, l = new Float32Array(n), r = new Float32Array(n);
    for (let k = 0; k < n; k++) { l[k] = i[2 * k] / 32768; r[k] = i[2 * k + 1] / 32768; }
    this.play(l, r);
  },
  play(l, r) {
    const ctx = this.ctx; if (!ctx) return;
    const now = ctx.currentTime;
    if (this.next < now + 0.02) this.next = now + 0.15;      // underrun: rebuild a small cushion
    if (this.next - now > 0.8) return;                          // too far behind: drop to cut latency
    const b = ctx.createBuffer(2, l.length, 48000);
    b.copyToChannel(l, 0); b.copyToChannel(r, 1);
    const src = ctx.createBufferSource(); src.buffer = b; src.connect(this.gain);
    src.start(this.next); this.next += b.duration;
  },
};

async function pickCodec() {
  if (!("AudioDecoder" in window)) return "pcm";
  try {
    const r = await AudioDecoder.isConfigSupported({ codec: "opus", sampleRate: 48000, numberOfChannels: 2 });
    return r.supported ? "opus" : "pcm";
  } catch (e) { return "pcm"; }
}

// ------------------------------------------------------------- spectrum + waterfall
const C = { spec: $("spec"), scale: $("scale"), wf: $("wf"), lut: null, map: null, W: 0 };

function buildLut() {
  const stops = [[0, [7, 19, 26]], [0.3, [14, 60, 72]], [0.55, [40, 150, 145]], [0.75, [126, 240, 227]],
                 [0.9, [255, 181, 71]], [1, [255, 245, 225]]];
  const lut = new Uint8Array(256 * 3);
  for (let i = 0; i < 256; i++) {
    const t = i / 255; let k = 0;
    while (k < stops.length - 2 && t > stops[k + 1][0]) k++;
    const [t0, c0] = stops[k], [t1, c1] = stops[k + 1], f = (t - t0) / (t1 - t0);
    for (let j = 0; j < 3; j++) lut[i * 3 + j] = Math.round(c0[j] + (c1[j] - c0[j]) * f);
  }
  C.lut = lut;
}

function resize() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  for (const c of [C.spec, C.scale, C.wf]) {
    if (c.hidden || c.closest("[hidden]") || !$("scopeBox").open) continue;   // hidden: keep its size and history
    const r = c.getBoundingClientRect();
    const w = Math.round(r.width * dpr), h = Math.round(r.height * dpr);
    if (c.width !== w || c.height !== h) {
      if (c === C.wf && c.width) {                              // keep waterfall history when resizing
        const tmp = document.createElement("canvas"); tmp.width = c.width; tmp.height = c.height;
        tmp.getContext("2d").drawImage(c, 0, 0);
        c.width = w; c.height = h; c.getContext("2d").drawImage(tmp, 0, 0, w, h);
      } else { c.width = w; c.height = h; }
    }
  }
  C.W = C.wf.width; C.map = null;
  drawScale(); drawSpec();
}

function xToHz(x, canvas) {
  const r = canvas.getBoundingClientRect();
  return S.state.center + ((x - r.left) / r.width - 0.5) * S.fs;
}
function hzToX(hz, w) { return ((hz - S.state.center) / S.fs + 0.5) * w; }
// FFT bins that belong to pixel x. Bin k's center frequency sits at x = k*W/N (see hzToX), so pixel
// [x, x+1) owns the bins whose centers fall inside it. Taking floor(x*N/W) instead would show each bin
// up to one bin (~1.2 kHz) right of where it really is.
function binRange(x, N, W) {
  let lo = Math.ceil(x * N / W), hi = Math.min(N, Math.ceil((x + 1) * N / W));
  if (hi <= lo) { lo = Math.min(N - 1, Math.round((x + 0.5) * N / W)); hi = lo + 1; }   // pixels narrower than a bin
  return [lo, hi];
}

function onFft(bytes) {
  const N = bytes.length; if (!S.state) return;
  S.lastFft = bytes;
  if (!S.levelsSet) autoLevels(bytes);
  // smoothed spectrum
  if (!S.specAvg || S.specAvg.length !== N) S.specAvg = Float32Array.from(bytes);
  else for (let i = 0; i < N; i++) S.specAvg[i] = S.specAvg[i] * 0.55 + bytes[i] * 0.45;
  if (S.showWf) drawWfRow(bytes);
  if (S.showSpec) drawSpec();
}

function drawWfRow(bytes) {
  const N = bytes.length, W = C.W; if (!W) return;
  if (!C.map || C.map.N !== N || C.map.W !== W) {
    const lo = new Uint32Array(W), hi = new Uint32Array(W);
    for (let x = 0; x < W; x++) [lo[x], hi[x]] = binRange(x, N, W);
    C.map = { N, W, lo, hi };
  }
  // waterfall row
  const ctx = C.wf.getContext("2d"), h = C.wf.height;
  ctx.drawImage(C.wf, 0, 0, W, h - 1, 0, 1, W, h - 1);
  const row = ctx.createImageData(W, 1), d = row.data;
  const min = +$("wfMin").value, range = +$("wfRange").value;
  for (let x = 0; x < W; x++) {
    let v = 0; for (let i = C.map.lo[x]; i < C.map.hi[x]; i++) if (bytes[i] > v) v = bytes[i];
    const db = S.fftFloor + v / 2;
    const t = Math.max(0, Math.min(255, Math.round((db - min) / range * 255))) * 3;
    d[x * 4] = C.lut[t]; d[x * 4 + 1] = C.lut[t + 1]; d[x * 4 + 2] = C.lut[t + 2]; d[x * 4 + 3] = 255;
  }
  ctx.putImageData(row, 0, 0);
}

// Spectrum and waterfall can each be hidden per listener; with both off the server stops sending FFT frames.
function applyScope() {
  const open = $("scopeBox").open;
  S.showSpec = open && $("showSpec").checked; S.showWf = open && $("showWf").checked;
  const any = S.showSpec || S.showWf;
  C.spec.hidden = !$("showSpec").checked; C.wf.hidden = !$("showWf").checked;
  document.querySelector(".scope").hidden = !($("showSpec").checked || $("showWf").checked);
  for (const l of document.querySelectorAll(".scopetools .lvl")) l.hidden = !($("showSpec").checked || $("showWf").checked);
  store("showSpec", $("showSpec").checked ? "1" : "0"); store("showWf", $("showWf").checked ? "1" : "0");
  store("scopeOpen", open ? "1" : "0");
  send({ type: "fft", on: any });
  resize();
}
$("showSpec").onchange = applyScope;
$("showWf").onchange = applyScope;
$("scopeBox").addEventListener("toggle", applyScope);

function autoLevels(bytes) {
  // first frame: put the noise floor near the bottom unless the listener saved their own levels
  S.levelsSet = true;
  if (load("wfMin") != null) return;
  const sorted = Array.from(bytes).sort((a, b) => a - b);
  const floor = S.fftFloor + sorted[sorted.length >> 1] / 2, peak = S.fftFloor + sorted[sorted.length - 1] / 2;
  $("wfMin").value = Math.round(floor - 8);
  $("wfRange").value = Math.max(30, Math.min(90, Math.round(peak - floor + 4)));
}

function drawSpec() {
  const c = C.spec, ctx = c.getContext("2d"), W = c.width, H = c.height;
  ctx.clearRect(0, 0, W, H);
  if (!S.state) return;
  const min = +$("wfMin").value, range = +$("wfRange").value + 10;
  // grid lines every 10 dB
  ctx.strokeStyle = "rgba(126,240,227,0.07)"; ctx.lineWidth = 1;
  for (let db = Math.ceil(min / 10) * 10; db < min + range; db += 10) {
    const y = H - (db - min) / range * H; ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
  }
  // tuned channel
  const st = S.state, x0 = hzToX(st.freq - st.bw / 2, W), x1 = hzToX(st.freq + st.bw / 2, W);
  ctx.fillStyle = "rgba(126,240,227,0.10)"; ctx.fillRect(x0, 0, Math.max(2, x1 - x0), H);
  ctx.fillStyle = "rgba(255,181,71,0.9)"; ctx.fillRect(hzToX(st.freq, W) - 1, 0, 2, H);   // centered on the exact frequency

  const a = S.specAvg; if (!a) return;
  const N = a.length;
  ctx.beginPath();
  for (let x = 0; x < W; x++) {
    const [lo, hi] = binRange(x, N, W);
    let v = 0; for (let i = lo; i < hi; i++) if (a[i] > v) v = a[i];
    const db = S.fftFloor + v / 2, y = H - (db - min) / range * H;
    x ? ctx.lineTo(x + 0.5, y) : ctx.moveTo(x + 0.5, y);         // plot at the pixel's center
  }
  ctx.strokeStyle = "#7ef0e3"; ctx.lineWidth = Math.max(1, W / 1200);
  ctx.shadowColor = "rgba(126,240,227,0.6)"; ctx.shadowBlur = 6; ctx.stroke(); ctx.shadowBlur = 0;
  ctx.lineTo(W, H); ctx.lineTo(0, H); ctx.closePath();
  const g = ctx.createLinearGradient(0, 0, 0, H); g.addColorStop(0, "rgba(126,240,227,0.18)"); g.addColorStop(1, "rgba(126,240,227,0)");
  ctx.fillStyle = g; ctx.fill();
}

function niceStep(span, px) {
  const target = span / Math.max(4, px / 110);
  for (const s of [1e3, 2e3, 5e3, 1e4, 2.5e4, 5e4, 1e5, 2e5, 5e5, 1e6, 2e6]) if (s >= target) return s;
  return 5e6;
}

function drawScale() {
  const c = C.scale, ctx = c.getContext("2d"), W = c.width, H = c.height;
  ctx.clearRect(0, 0, W, H);
  if (!S.state) return;
  const dpr = W / c.getBoundingClientRect().width;
  const lo = S.state.center - S.fs / 2, hi = S.state.center + S.fs / 2;
  const step = niceStep(S.fs, c.getBoundingClientRect().width);
  ctx.font = `${12 * dpr}px "Barlow SC", sans-serif`; ctx.textAlign = "center"; ctx.textBaseline = "middle";
  // broadcast-band channel ticks
  const b = S.band;
  if (hi > b.start * 1e6 && lo < b.stop * 1e6) {
    ctx.fillStyle = "rgba(126,240,227,0.25)";
    for (let f = b.start * 1e6; f <= b.stop * 1e6 + 1; f += b.step * 1e6) {
      if (f < lo || f > hi) continue; ctx.fillRect(Math.round(hzToX(f, W)), 0, 1, 5 * dpr);
    }
  }
  for (let f = Math.ceil(lo / step) * step; f < hi; f += step) {
    const x = hzToX(f, W);
    ctx.fillStyle = "rgba(126,240,227,0.45)"; ctx.fillRect(Math.round(x), H - 5 * dpr, 1, 5 * dpr);
    const dp = step >= 1e6 ? 0 : step >= 1e5 ? 1 : step >= 1e4 ? 2 : 3;
    ctx.fillStyle = "#3fa79c"; ctx.fillText(fmtMHz(f, dp), x, H / 2);
  }
}

// ------------------------------------------------------------- tuning
function snap(hz) {
  const st = S.state, b = S.band;
  if (st.mode === "wfm" && hz >= (b.start - 0.5) * 1e6 && hz <= (b.stop + 0.5) * 1e6) {
    const s = b.step * 1e6; return b.start * 1e6 + Math.round((hz - b.start * 1e6) / s) * s;
  }
  const s = +$("step").value; return Math.round(hz / s) * s;
}
function tune(hz) {
  if (!(hz > 0)) return;
  const r = S.hello && S.hello.tune_range;
  if (r && (hz < r[0] || hz > r[1])) {                     // say why, rather than quietly doing nothing
    toast(`This receiver tunes ${r[0] / 1e6} to ${r[1] / 1e6} MHz` +
      (r[0] >= 24e6 ? ". Its tuner can't receive below 24 MHz (AM broadcast needs an upconverter)." : "."));
    return;
  }
  send({ type: "tune", freq: +(hz / 1e6).toFixed(6) });
}
function stepBy(dir) { tune(S.state.freq + dir * +$("step").value); }

// hover readout: exact frequency (and level, on the spectrum) under the cursor
for (const c of [C.spec, C.scale, C.wf]) {
  c.addEventListener("mousemove", (e) => {
    if (!S.state) return;
    const hz = xToHz(e.clientX, c), el = $("cursor");
    let txt = `${(hz / 1e6).toFixed(4)} MHz`;
    const a = S.specAvg;
    if (a) {
      const k = Math.round((hz - S.state.center) / S.fs * a.length + a.length / 2);
      if (k >= 0 && k < a.length) txt += `   ${(S.fftFloor + a[k] / 2).toFixed(1)} dBFS`;
    }
    el.textContent = txt; el.hidden = false;
  });
  c.addEventListener("mouseleave", () => ($("cursor").hidden = true));
}
for (const c of [C.spec, C.scale, C.wf]) {
  c.addEventListener("click", (e) => S.state && tune(snap(xToHz(e.clientX, c))));
  c.addEventListener("wheel", (e) => { if (!S.state) return; e.preventDefault(); stepBy(e.deltaY < 0 ? 1 : -1); }, { passive: false });
}
$("up").onclick = () => stepBy(1);
$("down").onclick = () => stepBy(-1);
$("freqIn").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  let v = parseFloat(e.target.value.replace(",", ".")); if (!isFinite(v)) return;
  if (v > 2000) v /= 1000;                                       // typed kHz
  tune(v * 1e6); e.target.value = "";                            // stay focused: rapid-fire tuning
});
document.addEventListener("keydown", (e) => {
  if (!S.state || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) return;
  if (e.key === "ArrowRight") { stepBy(1); e.preventDefault(); }
  if (e.key === "ArrowLeft") { stepBy(-1); e.preventDefault(); }
});
$("bw").onchange = (e) => send({ type: "mode", mode: S.state.mode, bw: +e.target.value });
$("mono").onclick = () => send({ type: "mono", mono: $("mono").getAttribute("aria-pressed") !== "true" });
$("ccc").onclick = () => send({ type: "ccc", on: $("ccc").getAttribute("aria-pressed") !== "true" });
$("sca").onchange = (e) => send({ type: "sca", fc: e.target.value ? +e.target.value : null });
function renderSca() {
  const st = S.state; if (!st) return;
  const det = S.scaDet || [], wfm = st.mode === "wfm";
  $("annSca").classList.toggle("lit", wfm && det.length > 0);
  $("annSca").title = det.length ? `SCA subcarrier${det.length > 1 ? "s" : ""} detected: ${det.map((k) => k + " kHz").join(", ")}` : "SCA subcarrier detected";
  $("scaLabel").hidden = !wfm || (!det.length && !st.sca);
  for (const o of $("sca").options) if (o.value) o.disabled = !det.includes(+o.value / 1000) && +o.value !== st.sca;
  if (document.activeElement !== $("sca")) $("sca").value = st.sca ? String(st.sca) : "";
}
$("cccDepth").oninput = (e) => { $("cccDepthVal").textContent = `${e.target.value}%`; };
$("cccDepth").onchange = (e) => send({ type: "ccc", depth: +e.target.value });
$("play").onclick = () => {
  if (Audio.blocked()) { Audio.ctx.resume().catch(() => {}); Audio.unkick(); store("audioOff", "0"); }
  else Audio.start();
};
$("hdadjOn").onclick = () => send({ type: "hdadj", on: $("hdadjOn").getAttribute("aria-pressed") !== "true" });
$("nr").onclick = () => send({ type: "nr", on: $("nr").getAttribute("aria-pressed") !== "true" });
$("afilt").onclick = () => send({ type: "afilt", on: $("afilt").getAttribute("aria-pressed") !== "true" });
$("wfMin").oninput = () => { drawSpec(); store("wfMin", $("wfMin").value); };
$("wfRange").oninput = () => { drawSpec(); store("wfRange", $("wfRange").value); };

const DEFAULT_STEP = { wfm: 200000, nfm: 12500, am: 10000, usb: 1000, lsb: 1000 };
function buildModes() {
  const box = $("modes"); box.innerHTML = "";
  for (const m of Object.keys(S.modes)) {
    const b = document.createElement("button"); b.textContent = m.toUpperCase(); b.dataset.mode = m;
    b.onclick = () => {
      send({ type: "mode", mode: m });
      const st = $("step"), want = String(m === "wfm" ? Math.round(S.band.step * 1e6) : DEFAULT_STEP[m]);
      if (![...st.options].some((o) => o.value === want)) st.add(new Option(`${+want / 1000} kHz`, want));
      st.value = want;
    };
    box.appendChild(b);
  }
}

// ------------------------------------------------------------- display window
function renderState() {
  const st = S.state; if (!st) return;
  updateSeen();
  $("freq").textContent = segFreq(st.freq);
  $("modeLabel").textContent = st.mode.toUpperCase();
  for (const b of $("modes").children) b.setAttribute("aria-pressed", b.dataset.mode === st.mode);
  const bw = $("bw"); bw.innerHTML = "";
  for (const v of st.bw_choices) bw.add(new Option(v >= 1000 ? `${v / 1000} kHz` : `${v} Hz`, v));
  bw.value = st.bw;
  $("mono").setAttribute("aria-pressed", !!st.mono);
  renderSca();
  // the FM broadcast band is WFM only: no mode buttons there
  $("modes").hidden = st.freq >= 87e6 && st.freq <= 108e6;
  $("hdadjOn").setAttribute("aria-pressed", st.hdadj_on !== false);
  $("hdadjOn").hidden = st.mode !== "wfm";
  $("hdadjRead").hidden = !st.hdadj;
  if (st.hdadj) {
    $("hdadj").textContent = `HD-adj ${st.hdadj < 0 ? "\u2193" : "\u2191"} ${st.hdc ? "cancelled" : "filtered"}`;
    $("hdadjRead").title = `An HD station's digital sideband covers the ${st.hdadj < 0 ? "lower" : "upper"} half of this channel ` +
      `(from the station 200 kHz ${st.hdadj < 0 ? "below" : "above"}). ` + (st.hdc
        ? "It's being decoded and subtracted, so the whole channel is used."
        : st.hdc_weak
        ? "The canceller is locked, but this station is too weak: what cancelling leaves behind would still bury it, so only the clean half is used."
        : "Only the clean half is used (clearer, but more distorted) until the sideband canceller locks on, which takes a couple of seconds.");
  }
  $("nr").setAttribute("aria-pressed", st.nr_on !== false);
  $("nr").hidden = st.mode !== "wfm";
  $("afilt").setAttribute("aria-pressed", st.afilt_on !== false);
  $("afilt").hidden = st.mode !== "wfm";
  // the current width when narrowed shows in the Filter dropdown already -- no need to repeat it here
  $("ccc").setAttribute("aria-pressed", !!st.ccc);
  $("annCci").classList.toggle("confirmed", !!st.cci);   // renderMeter() owns the plain "lit" state
  $("ccc").hidden = !st.ccc_ok || st.mode !== "wfm";
  $("cccDepthLabel").hidden = $("ccc").hidden || !st.ccc;
  if (st.ccc_depth != null && document.activeElement !== $("cccDepth")) {
    const pct = Math.round(st.ccc_depth * 100);
    $("cccDepth").value = pct; $("cccDepthVal").textContent = `${pct}%`;
  }
  $("lockstate").hidden = !st.locked;
  $("lockBtn").textContent = st.locked ? "Unlock tuning" : "Lock tuning";
  $("scanBtn").textContent = st.scanning ? "Stop scan" : "Scan the band";
  if (!st.scanning && !st.optimizing && !st.calibrating) $("scanBanner").hidden = true;
  // the optimizer and calibration need the tuner to themselves, admin included
  const locked = ((st.locked || st.scanning) && !S.admin) || st.optimizing || st.calibrating;
  $("calBtn").disabled = !!(st.scanning || st.optimizing || st.calibrating);
  renderCalib();
  for (const id of ["up", "down", "freqIn", "bw", "mono", "hdadjOn", "nr", "afilt", "ccc", "cccDepth", "sca", "gain", "optBtn"]) $(id).disabled = locked;
  $("optBtn").textContent = st.optimizing ? "Optimizing\u2026" : "Optimize";
  const g = $("gain"), gv = st.gain === "auto" || st.gain == null ? "auto" : String(st.gain);
  // AGC isn't offered, but config.toml can still start the tuner on it: show that short, not blank
  if (![...g.options].some((o) => o.value === gv)) g.add(new Option(gv === "auto" ? "AGC" : `${gv} dB`, gv));
  g.value = gv;
  for (const b of $("modes").children) b.disabled = locked;
  renderHd();
  drawScale(); drawSpec();
}

function renderRds() {
  updateSeen();
  const r = S.rds, wfm = S.state && S.state.mode === "wfm";
  const ps = $("ps");
  if (r.ps) { ps.textContent = segText(r.ps, 8); ps.className = ""; }
  else if (r.partial_ps) { ps.textContent = segText(r.partial_ps, 8); ps.className = "partial"; }
  else { ps.textContent = ""; ps.className = ""; }
  $("pi").textContent = r.pi ? r.pi.padStart(4, "!") : "";
  $("pi").style.opacity = r.pi && !r.pi_ok ? 0.45 : 1;
  renderCall();
  renderRdsDetails();
  renderOverrides();
  $("pty").textContent = [r.pty, r.ptyn && r.ptyn !== r.pty ? r.ptyn : null].filter(Boolean).join(" \u00b7 ");
  const rt = $("rt");
  if (r.rt) { rt.textContent = r.rt.trim(); rt.className = "rt"; }
  else if (r.partial_rt) { rt.textContent = r.partial_rt; rt.className = "rt partial"; }
  else rt.textContent = wfm && S.hello && !S.hello.rds_ok ? (S.hello.rds_error || "RDS decoder unavailable") : "";
  $("annTp").classList.toggle("lit", !!r.tp);
  $("annTa").classList.toggle("lit", !!r.ta);
  $("annMs").classList.toggle("lit", !!r.ms);
  $("annRds").classList.toggle("lit", !!r.groups && !!r.pi);
  $("bler").textContent = r.bler != null ? `${r.bler}%` : "--";
  const af = $("af"); af.innerHTML = "";
  for (const f of r.af || []) {
    const b = document.createElement("button"); b.textContent = f.toFixed(1);
    b.title = "Alternative frequency: tune here"; b.onclick = () => tune(f * 1e6); af.appendChild(b);
  }
}

// Show the station actually identified; when its PI decodes to some other call (stations often
// keep sending an old or borrowed PI), say so instead of presenting the PI's call as the station.
function renderCall() {
  const r = S.rds, t = S.tx, el = $("call"), piBox = $("pi").parentElement;
  const piCall = r.callsign || r.callsign_derived || "";
  const real = t && (t.real_call || (t.best && t.best.call ? t.best.call.split("-")[0] : "")) || "";
  const falsePi = !!(t && t.pi_mismatch && piCall);
  el.textContent = real || piCall;
  piBox.classList.toggle("falsepi", falsePi);
  piBox.title = falsePi ? `False PI: ${r.pi} decodes to ${piCall}` : "";
  if (falsePi) {
    const note = document.createElement("span");
    note.className = "derived mismatch";
    if (real) {
      note.textContent = ` false PI (${piCall})`;
      note.title = `${real} transmits PI ${r.pi}, which decodes to ${piCall}, not its own call sign` +
        (t.matched_by === "override" ? ". Set by an admin." : t.matched_by === "hd" ? ". Identified from its HD Radio station name." : "");
    } else {
      note.textContent = " PI may be false";
      note.title = `PI ${r.pi} decodes to ${piCall}, which isn't licensed on this frequency`;
    }
    el.appendChild(note);
  }
  renderDist();
}

const KM_MI = 0.621371;
function haversine(a, b) {
  const R = 6371, rad = Math.PI / 180, dlat = (b[0] - a[0]) * rad, dlon = (b[1] - a[1]) * rad;
  const h = Math.sin(dlat / 2) ** 2 + Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dlon / 2) ** 2;
  const km = 2 * R * Math.asin(Math.sqrt(h));
  const y = Math.sin(dlon) * Math.cos(b[0] * rad);
  const x = Math.cos(a[0] * rad) * Math.sin(b[0] * rad) - Math.sin(a[0] * rad) * Math.cos(b[0] * rad) * Math.cos(dlon);
  return [km, (Math.atan2(y, x) / rad + 360) % 360];
}
function compassPoint(deg) {
  return ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"][Math.round(deg / 22.5) % 16];
}
// angle between two headings, 0..180
function angDiff(a, b) { const d = Math.abs(((a - b) % 360) + 360) % 360; return d > 180 ? 360 - d : d; }

// ------------------------------------------------------------- possible stations + antenna
function renderNearby() {
  const box = $("cands"), nb = S.nearby, t = S.tx, ant = S.antenna || {};
  box.innerHTML = "";
  if (!nb || !nb.freq || !S.state || S.state.mode !== "wfm") return;
  const head = document.createElement("div"); head.className = "head";
  const list = nb.stations || [];
  head.append(!S.hello.qth_set ? "Set the receiver location to list possible stations"
    : list.length ? `Possible stations on ${fmtMHz(nb.freq, 1)} within ${nb.radius_mi} mi` : `Nothing licensed on ${fmtMHz(nb.freq, 1)} within ${nb.radius_mi} mi`);
  if (S.hello.qth_set && list.length) {      // the explanation: hidden in the compact layout
    const more = document.createElement("span"); more.className = "more";
    more.textContent = (list.some((s) => s.via === "tropo" || s.via === "es") ? ", plus farther ones the current tropo / Es openings point to" : "") +
      `, likeliest first (rough estimate from ERP, HAAT, distance${ant.heading != null ? ", antenna heading" : ""}` +
      `${(S.prop && ((S.prop.tropo || []).length || (S.prop.es || []).length)) ? " and current tropo / Es" : ""})`;
    head.append(more);
  }
  box.appendChild(head);
  if (!list.length) return;
  const real = t && (t.real_call || (t.best && t.best.call)) || null;
  const beam = ant.heading != null ? ant.beamwidth / 2 : null;
  const tbl = document.createElement("table"), thead = document.createElement("thead"), body = document.createElement("tbody");
  thead.innerHTML = "<tr><th>Call</th><th>Format</th><th>Location</th><th class=num>mi</th><th><span class=lg>Direction</span><span class=sm>Dir</span></th><th class=num>ERP</th><th class=num>HAAT</th><th>PI</th></tr>";
  for (const s of list) {
    const tr = document.createElement("tr");
    const inBeam = beam != null && s.bearing != null && angDiff(s.bearing, ant.heading) <= beam;
    if (real && s.call && s.call === real.split("-")[0]) tr.classList.add("hit");
    else if (beam != null && !inBeam) tr.classList.add("dim");
    const erp = s.erp_kw == null ? "" : s.erp_kw >= 1 ? `${+s.erp_kw.toFixed(1)} kW` : `${Math.round(s.erp_kw * 1000)} W`;
    const cells = [s.call || s.station || "?", s.format || "", [s.city, s.state || (s.itu !== "USA" ? s.itu : "")].filter(Boolean).join(", "),
      Math.round(s.dist_km * KM_MI), s.bearing != null ? `${s.bearing}\u00b0 ${compassPoint(s.bearing)}${inBeam ? " \u25c9" : ""}` : "",
      erp, s.haat_m != null ? `${Math.round(s.haat_m)} m` : "", s.pi || ""];
    cells.forEach((v, i) => {
      const td = document.createElement("td"); td.textContent = v;
      if (i === 0 && (s.via === "tropo" || s.via === "es")) {
        const tag = document.createElement("span"); tag.className = `via ${s.via}`;
        tag.textContent = s.via === "es" ? "Es" : "TROPO";
        tag.title = s.via === "es" ? "Beyond the usual range, in line with an FM-capable Sporadic E cloud"
          : "Beyond the usual range, in the direction of a tropo duct";
        td.append(" ", tag);
      }
      if (i === 3 || i === 5 || i === 6) td.className = "num";
      if (i === 1) { td.className = "fmt"; td.title = v; }
      if (i === 2) { td.className = "loc"; td.title = v; }
      if (i === 4 && s.bearing != null) {        // compass point in its own span: the compact layout shows degrees only
        td.textContent = `${s.bearing}\u00b0`;
        const cp = document.createElement("span"); cp.className = "cp"; cp.textContent = ` ${compassPoint(s.bearing)}`;
        td.append(cp, inBeam ? " \u25c9" : "");
      }
      if (i === 4 && inBeam) td.title = "Inside the antenna's beam";
      tr.appendChild(td);
    });
    if (s.bearing != null) {                                    // hover: show its direction on the compass
      tr.onmouseenter = () => {
        $("hoverNeedle").style.transform = `rotate(${s.bearing}deg)`;
        document.querySelector(".compass").classList.add("hov");
      };
    }
    body.appendChild(tr);
  }
  tbl.append(thead, body); box.appendChild(tbl);
}

// the list re-renders under the pointer as RDS and antenna updates arrive, so the needle is
// cleared when the pointer leaves the list, not when a row goes away
function unhover() { document.querySelector(".compass").classList.remove("hov"); }
$("cands").onmouseleave = unhover;
$("cands").onmouseover = (e) => { if (!e.target.closest("tbody tr")) unhover(); };
$("cands").onmousemove = (e) => {           // rows rebuilt under a still pointer get no mouseenter: re-arm on the next move
  const tr = e.target.closest("tbody tr"); if (tr && tr.onmouseenter && !document.querySelector(".compass.hov")) tr.onmouseenter();
};

function renderAntenna() {
  const a = S.antenna || {}, on = a.heading != null, top = $("antTop");
  top.hidden = !on;
  if (on) {
    top.textContent = `Antenna ${a.heading}\u00b0 ${compassPoint(a.heading)}`;
    top.title = `Directional antenna heading, set ${a.time ? ago(a.time) : ""}${a.by ? " by " + a.by : ""}` +
      ` (beam ${a.beamwidth}\u00b0 wide)`;
    $("antNeedle").style.transform = `rotate(${a.heading}deg)`;
  }
  document.querySelector(".compass").classList.toggle("anton", on);
  if ($("antIn") !== document.activeElement) $("antIn").value = on ? a.heading : "";
  renderNearby();
}
$("antForm").onsubmit = (e) => {
  e.preventDefault();
  const v = parseFloat($("antIn").value);
  if (isFinite(v) && v >= 0 && v <= 360) send({ type: "admin", action: "antenna", heading: v % 360 });
};
$("antClear").onclick = () => send({ type: "admin", action: "antenna", heading: null });

function renderGainRange(r) {
  if (!r) return;
  if ($("gainMin") !== document.activeElement) $("gainMin").value = r.min;
  if ($("gainMax") !== document.activeElement) $("gainMax").value = r.max;
}
$("gainRangeForm").onsubmit = (e) => {
  e.preventDefault();
  const lo = parseFloat($("gainMin").value), hi = parseFloat($("gainMax").value);
  if (isFinite(lo) && isFinite(hi) && lo >= 0 && hi > lo && hi <= 60)
    send({ type: "admin", action: "fm_gain_range", min: lo, max: hi });
};

function renderIdleScanConfig(cfg) {
  if (!cfg) return;
  const focused = document.activeElement;
  if ($("idleEnabled") !== focused) $("idleEnabled").checked = cfg.enabled;
  if ($("idleMinutes") !== focused) $("idleMinutes").value = cfg.idle_minutes;
  if ($("idleDwell") !== focused) $("idleDwell").value = cfg.dwell_s;
  if ($("idleMaxDwell") !== focused) $("idleMaxDwell").value = cfg.max_dwell_s;
  if ($("idleRecordNew") !== focused) $("idleRecordNew").checked = cfg.record_new;
}
$("idleScanForm").onsubmit = (e) => {
  e.preventDefault();
  send({
    type: "admin", action: "idle_scan_config", enabled: $("idleEnabled").checked,
    idle_minutes: parseFloat($("idleMinutes").value), dwell_s: parseFloat($("idleDwell").value),
    max_dwell_s: parseFloat($("idleMaxDwell").value), record_new: $("idleRecordNew").checked,
  });
};
$("idleScanDefaults").onclick = () => send({ type: "admin", action: "idle_scan_defaults" });
$("idleScanRun").onclick = () => send({ type: "admin", action: "idle_scan_now" });
$("idleScanStop").onclick = () => send({ type: "admin", action: "idle_scan_stop" });
function renderIdleScanning(on) {
  $("idleScanRun").hidden = on;
  $("idleScanStop").hidden = !on;
  if (!on) $("idleScanProgress").textContent = "";
}

// Air miles to the identified transmitter (or the location an HD station broadcasts).
function renderDist() {
  const t = S.tx, b = t && t.best, el = $("dist");
  let km = b && b.dist_km != null ? b.dist_km : null, brg = b ? b.bearing : null;
  const hdLoc = S.hd && S.hd.sync && S.hd.location, qth = S.hello && S.hello.qth_pos;
  if (km == null && hdLoc && qth && Math.abs(hdLoc[0]) > 1) [km, brg] = haversine(qth, hdLoc);
  el.textContent = km != null ? `${Math.round(km * KM_MI).toLocaleString()} mi${brg != null ? `  ${Math.round(brg)}° ${compassPoint(brg)}` : ""}` : "";
}

function renderTx() {
  renderCall();
  renderNearby();
  const t = S.tx, main = $("txMain"), sub = $("txSub"), comp = document.querySelector(".compass");
  comp.classList.remove("on");
  const dbEmpty = S.hello && !S.hello.db.fmdx && !S.hello.db.fcc;
  if (!t) {
    main.textContent = dbEmpty ? "No transmitter data yet" : (S.rds.pi ? "Confirming PI code" : "Waiting for a PI code");
    sub.textContent = dbEmpty ? (S.hello.qth_set ? "Downloading, or the download failed (see server log)" : "Set location.lat and lon in config.toml") : "";
    return;
  }
  const b = t.best;
  if (b) {
    main.textContent = [b.station || b.call, b.city].filter(Boolean).join(", ");
    const bits = [[b.state, b.itu].filter(Boolean).join(" "), b.erp_kw != null ? `${b.erp_kw} kW` : null,
      b.dist_km != null ? `${Math.round(b.dist_km * KM_MI)} mi / ${Math.round(b.dist_km)} km` : null,
      b.bearing != null ? `${Math.round(b.bearing)}°` : null];
    if (t.pi_mismatch) bits.push(`false PI: sends ${t.derived_call}'s`);
    sub.textContent = bits.filter(Boolean).join("   ") + (t.others && t.others.length ? `   +${t.others.length} more` : "");
    if (b.bearing != null) { comp.classList.add("on"); $("needle").style.transform = `rotate(${b.bearing}deg)`; }
  } else if (dbEmpty) {
    main.textContent = "No transmitter data loaded";
    sub.textContent = S.hello.qth_set ? "The download hasn't finished or failed (see the server log)" : "Set location.lat and lon in config.toml";
  } else {
    main.textContent = t.real_call ? `${t.real_call}: not in the transmitter data`
      : t.pi_mismatch ? `PI decodes to ${t.derived_call}, not on this frequency`
      : t.derived_call ? `${t.derived_call}: not in the transmitter data` : "PI code not in the transmitter data";
    const c = (t.candidates || [])[0];
    sub.textContent = c ? `Strongest on this channel: ${c.station || c.call}, ${c.city || ""} ${c.dist_km != null ? Math.round(c.dist_km * KM_MI) + " mi" : ""}` : "";
  }
}

function renderMeter(m) {
  $("snr").textContent = m.snr != null ? m.snr.toFixed(0) : "--";
  $("level").textContent = m.level != null ? m.level.toFixed(0) : "--";
  $("noise").textContent = m.noise != null ? m.noise.toFixed(0) : "--";
  const rel = m.noise_rel != null ? m.noise_rel : null;
  const nr = $("noiseRel");
  nr.textContent = rel == null ? "" : rel >= 3 ? `high (+${rel.toFixed(0)} dB)` : rel <= -3 ? "low" : "normal";
  nr.className = "noiserel" + (rel == null ? "" : rel >= 6 ? " bad" : rel >= 3 ? " warn" : "");
  const v = Math.max(0, Math.min(METER_MAX + 2, m.snr || 0));   // pins just past full scale, like a real movement
  $("smNeedle").style.transform = `rotate(${meterAngle(v)}deg)`;
  $("smeter").classList.toggle("hot", v >= 50);
  // (((((Stereo))))): the word lights with a stereo pilot; 0-5 arcs each side light with the blend
  const st = !!m.stereo && !(S.state && S.state.mono);
  const arcs = st ? (m.blend != null ? m.blend : 100) / 20 : 0;   // 0..5, fractional
  $("annSt").classList.toggle("lit", st);
  const ii = $("annSt").children;                     // 5 left (outermost first), 5 right (innermost first)
  for (let k = 0; k < 5; k++) {
    const n = k + 1;                                  // arc number counting out from the word
    const lvl = Math.max(0, Math.min(1, arcs - (n - 1)));   // 1 = fully lit, between = partly
    for (const el of [ii[4 - k], ii[5 + k]]) {
      el.textContent = el === ii[4 - k] ? "(" : ")";
      el.classList.toggle("on", lvl > 0);
      el.style.opacity = lvl > 0 && lvl < 1 ? String(0.35 + 0.65 * lvl) : "";
    }
  }
  const det = m.sca || [];
  if (String(det) !== String(S.scaDet || [])) { S.scaDet = det; renderSca(); }
  $("annSt").title = !m.stereo ? "Mono: no stereo pilot" : S.state && S.state.mono ? "Stereo pilot present, but Force mono is on"
    : `Stereo: ${m.blend != null ? m.blend : 100}% of the stereo (L\u2212R) channel mixed in` +
      (m.stereo_snr != null ? ` (stereo channel ~${Math.round(m.stereo_snr)} dB above its noise)` : "") +
      ". It blends towards mono as the signal gets noisy, to cut hiss.";
  if (m.hdc_snr != null && S.state && S.state.hdc)
    $("hdadjRead").title = `An HD station's sideband is being decoded and subtracted (decision quality ${m.hdc_snr} dB: ` +
      `${m.hdc_snr >= 8 ? "excellent" : m.hdc_snr >= 6 ? "good" : "fair"}), so the whole channel is used.`;
  $("duRead").hidden = m.du == null;
  if (m.du != null) $("du").textContent = m.du.toFixed(0);
  const confirmed = !!(S.state && S.state.cci);
  const cci = $("annCci");
  cci.classList.toggle("lit", !!m.multipath || confirmed);
  cci.classList.toggle("confirmed", confirmed);
  cci.title = confirmed
    ? "Confirmed: the co-channel canceller is on and pulling out a different, independent station here"
    : m.multipath
    ? `Turning on the co-channel canceller might pull out a second, weaker station here (D/U ~${m.du.toFixed(0)} dB) ` +
      "-- or it could just be multipath from this same transmitter; turning it on will show which."
    : "Turning on the co-channel canceller might pull out a second, weaker station here";
}

// ------------------------------------------------------------- HD Radio
function renderHd() {
  updateSeen(); renderHdDetails();
  const h = S.hd, box = $("hdbox"), wfm = S.state && S.state.mode === "wfm";
  $("annHd").classList.toggle("lit", !!(h && h.sync));
  box.hidden = !(S.hello && wfm);
  if (box.hidden) return;
  if (!S.hello.hd_ok) {
    $("hdName").textContent = "HD Radio unavailable"; $("hdSlogan").textContent = ""; $("hdSig").textContent = "";
    $("hdProgs").innerHTML = ""; $("hdNow").textContent = ""; $("hdMsg").textContent = S.hello.hd_error || "";
    $("hdArt").hidden = $("hdLogo").hidden = true;
    return;
  }
  const progs = (h && h.programs) || [];
  $("hdName").textContent = h && h.name ? h.name.trim() : (h && h.sync ? "HD Radio" : "No HD signal");
  $("hdSlogan").textContent = h && h.slogan ? h.slogan : "";
  $("hdSig").textContent = !h || !h.sync ? "Searching for a digital signal" :
    [`MER ${h.mer != null ? h.mer + " dB" : "--"}`, `BER ${h.ber != null ? h.ber + "%" : "--"}`].join("  ");
  // program buttons: Analog plus every program the station carries
  const bar = $("hdProgs"); bar.innerHTML = "";
  const choices = [{ program: null, label: "Analog" }, ...progs.map((p) => ({ ...p, label: `HD${p.program + 1}` }))];
  for (const c of choices) {
    const b = document.createElement("button");
    b.textContent = c.label;
    b.setAttribute("aria-pressed", S.program === c.program);
    if (c.program != null) {
      b.title = [c.name, c.type].filter(Boolean).join(" · ") + (c.live ? "" : " (buffering; analog until it starts)");
      if (!c.live) b.classList.add("pending");
    } else b.title = "The analog FM broadcast";
    b.onclick = () => { S.program = c.program; send({ type: "program", program: c.program }); renderHd(); };
    bar.appendChild(b);
  }
  // now playing: the selected program, or HD1 while on analog
  const sel = progs.find((p) => p.program === (S.program != null ? S.program : 0));
  const playing = S.program != null && sel && sel.live;
  const now = sel ? [sel.title, sel.artist && sel.artist.trim()].filter(Boolean).join(" \u2014 ") : "";
  $("hdNow").textContent = now ? (now + (sel.album ? `  (${sel.album})` : "")) : "";
  $("hdMsg").textContent = [S.program != null && !playing ? "Playing analog until this program has buffered" : "",
    h && h.alert ? `ALERT: ${h.alert}` : "", h && h.message ? h.message : ""].filter(Boolean).join("  \u00b7  ");
  const art = sel && sel.art != null ? `/api/hd/lot/${sel.art}` : null;
  setImg($("hdArt"), art); setImg($("hdLogo"), h && h.logo != null ? `/api/hd/lot/${h.logo}` : null);
}
function setImg(img, src) {
  if (!src) { img.hidden = true; img.removeAttribute("src"); return; }
  if (img.getAttribute("src") !== src) { img.onerror = () => (img.hidden = true); img.onload = () => (img.hidden = false); img.src = src; }
}

// ------------------------------------------------------------- RDS details
const RTP_NAMES = { "item.title": "Title", "item.artist": "Artist", "item.album": "Album", "programme.now": "Now",
  "programme.next": "Next", "programme.host": "Host", "info.news": "News", "stationname.long": "Station name" };
function renderRdsDetails() {
  if (!$("rdsBox").open) return;
  const r = S.rds, dl = $("rdsList"); dl.innerHTML = "";
  const row = (k, v, cls) => {
    if (v == null || v === "" || (Array.isArray(v) && !v.length)) return;
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = k; dd.textContent = v; if (cls) dd.className = cls; dl.append(dt, dd);
  };
  const t = S.tx, piCall = r.callsign || r.callsign_derived;
  row("PI", r.pi ? `${r.pi}  (${r.pi_hits} receptions${r.pi_ok ? ", confirmed" : ""})` : null, "mono");
  row("PI decodes to", piCall ? piCall + (t && t.pi_mismatch ? `  (false PI: the station is ${t.real_call || "unknown"})` : "") : null);
  row("Uncertain call", r.callsign_uncertain);
  row("PS", r.ps ? r.ps.trim() : r.partial_ps ? `${r.partial_ps} (partial)` : null, "mono");
  row("PS history", (r.ps_history || []).map((x) => x.trim()).join("  |  "), "mono");
  row("Long PS", r.long_ps);
  row("RadioText", r.rt ? r.rt.trim() + (r.rt_ab ? `  [${r.rt_ab}]` : "") : r.partial_rt ? `${r.partial_rt} (partial)` : null);
  row("RT history", (r.rt_history || []).slice(0, -1).reverse().join("\n"), "pre");
  for (const [k, v] of Object.entries(r.rtplus || {})) row(`RT+ ${RTP_NAMES[k] || k}`, v);
  row("Enhanced RT", r.ert);
  row("PTY", r.pty); row("PTYN", r.ptyn);
  row("Flags", [r.tp ? "TP" : r.tp === false ? "no TP" : null, r.ta ? "TA" : null,
    r.ms === true ? "Music" : r.ms === false ? "Speech" : null].filter(Boolean).join(", "));
  const di = r.di || {};
  row("Decoder info", Object.keys(di).length ? ["stereo", "artificial_head", "compressed", "dynamic_pty"]
    .filter((k) => k in di).map((k) => `${k.replace("_", " ")}: ${di[k] ? "yes" : "no"}`).join(", ") : null);
  row("Clock time", r.clock ? new Date(r.clock).toLocaleString() + `  (${r.clock})` : null);
  row("Alt. frequencies", (r.af || []).map((f) => f.toFixed(1)).join("  "));
  row("Country / ECC", [r.country, r.ecc != null ? `ECC ${r.ecc}` : null].filter(Boolean).join("  "));
  row("Language", r.language);
  row("Programme item", r.pin ? [r.pin.number, r.pin.day && `day ${r.pin.day}`, r.pin.time].filter(Boolean).join("  ") : null);
  for (const [pi, e] of Object.entries(r.eon || {}))
    row(`Other network ${pi}`, [e.ps && e.ps.trim(), e.kilohertz && (e.kilohertz / 1000).toFixed(1) + " MHz",
      e.af && e.af.length ? "AF " + e.af.map((f) => (f > 1000 ? f / 1000 : f).toFixed(1)).join(" ") : null,
      e.prog_type, e.tp ? "TP" : null, e.ta ? "TA" : null].filter(Boolean).join("  \u00b7  "));
  row("Open data apps", Object.entries(r.oda || {}).map(([g, n]) => `${g}: ${n}`).join(",  "));
  const ti = r.tmc_info || {};
  row("Traffic (TMC)", Object.keys(ti).length || (r.tmc || []).length ? [ti.provider_name,
    ti.encrypted || ti.encryption_id != null ? "encrypted (locations need the provider's key)" : null,
    ti.location_table != null ? `location table ${ti.location_table}` : null, ti.service_id != null ? `service ${ti.service_id}` : null,
    `${(r.tmc || []).length} message${(r.tmc || []).length === 1 ? "" : "s"}`].filter(Boolean).join("  \u00b7  ") : null);
  row("TMC messages", (r.tmc || []).slice().reverse().slice(0, 8).map((msg) => [
    (msg.events || []).map((e) => e.description || e.code).filter(Boolean).join(", ") || msg.description,
    msg.location != null ? `at location ${msg.location}` : null, msg.extent != null ? `extent ${msg.extent}` : null,
    msg.direction != null ? `dir ${msg.direction}` : null].filter(Boolean).join("  ")).join("\n"), "pre");
  row("Emergency warning", r.ews != null ? String(r.ews) : null);
  row("Groups", r.groups ? `${r.groups} total:  ` + Object.entries(r.group_counts || {})
    .sort((a, b) => b[1] - a[1]).map(([g, n]) => `${g} \u00d7${n}`).join("  ") : null, "mono");
  row("Block errors", r.bler != null ? `${r.bler}%` : null);
  if (!dl.children.length) { const p = document.createElement("dd"); p.className = "muted"; p.textContent = "No RDS yet"; dl.append(p); }
}
$("rdsBox").addEventListener("toggle", () => { store("rdsOpen", $("rdsBox").open ? "1" : "0"); renderRdsDetails(); });

// RDS / HD details appear once that data has been received on the tuned frequency, and stay through
// dropouts until the next retune
function updateSeen() {
  const st = S.state; if (!st) return;
  if (!S.seen || S.seen.freq !== st.freq) S.seen = { freq: st.freq, rds: false, hd: false };
  const wfm = st.mode === "wfm";
  if (S.rds && (S.rds.groups > 0 || S.rds.pi)) S.seen.rds = true;
  if (S.hd && S.hd.sync) S.seen.hd = true;
  $("rdsBox").hidden = !(wfm && S.seen.rds);
  $("hdDetails").hidden = !(wfm && S.seen.hd);
}

// ------------------------------------------------------------- HD details + data-service maps
function renderHdDetails() {
  if ($("hdDetails").hidden || !$("hdDetails").open) return;
  const h = S.hd || {}, dl = $("hdList"); dl.innerHTML = "";
  const row = (k, v, cls) => {
    if (v == null || v === "" || (Array.isArray(v) && !v.length)) return;
    const dt = document.createElement("dt"), dd = document.createElement("dd");
    dt.textContent = k; dd.textContent = v; if (cls) dd.className = cls; dl.append(dt, dd);
  };
  row("Station", [h.name, h.slogan].filter(Boolean).join("  \u00b7  "));
  row("Message", h.message);
  row("Emergency alert", h.alert);
  row("Facility ID", h.facility_id != null ? `${h.facility_id}${h.country ? "  (" + h.country + ")" : ""}` : null);
  row("Transmitter", h.location ? `${h.location[0].toFixed(4)}, ${h.location[1].toFixed(4)}` : null);
  row("Signal", [h.sync ? "in sync" : "no sync (last data kept)", h.mer != null ? `MER ${h.mer} dB` : null,
    h.ber != null ? `BER ${h.ber}%` : null].filter(Boolean).join("  \u00b7  "));
  for (const p of h.programs || [])
    row(`HD${p.program + 1}`, [p.name, p.type, [p.artist, p.title].filter(Boolean).join(" \u2013 "),
      p.live ? null : "(not playing)"].filter(Boolean).join("  \u00b7  "));
  row("Data services", (h.data_services || []).map((d) => d.type + (d.mime ? ` (${d.mime})` : "")).join(",  "));
  const m = h.maps || {};
  row("Maps", [m.traffic && "traffic", m.weather && "weather radar"].filter(Boolean).join(", ") ||
    ((h.data_services || []).some((d) => /map|navig/i.test(d.type)) ? "listed; waiting for the next transmission (every few minutes)" : null));
  if (!dl.children.length) { const p = document.createElement("dd"); p.className = "muted"; p.textContent = "No HD data yet"; dl.append(p); }
  drawHdMaps();
}
$("hdDetails").addEventListener("toggle", () => {
  store("hdOpen", $("hdDetails").open ? "1" : "0"); renderHdDetails();
  for (const k of ["traffic", "weather"]) if (S.lmap && S.lmap[k]) S.lmap[k].map.invalidateSize();
});
const fmtTtn = (ts) => {                    // "20261002_1734" (UTC) -> local time
  const mt = /^(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})$/.exec(ts || ""); if (!mt) return ts || "";
  return new Date(Date.UTC(+mt[1], mt[2] - 1, +mt[3], +mt[4], +mt[5])).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
};
function leafletMap(kind) {
  S.lmap = S.lmap || {};
  if (S.lmap[kind]) return S.lmap[kind];
  const map = L.map(`${kind}Map`, { attributionControl: true, zoomSnap: 0.25 });
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 12,
    attribution: '\u00a9 <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>' }).addTo(map);
  if (S.hello && S.hello.qth_pos)
    L.circleMarker(S.hello.qth_pos, { radius: 5, color: "#ffb547", weight: 2, fillOpacity: 0.6 }).addTo(map).bindTooltip("Receiver");
  return (S.lmap[kind] = { map, overlay: null, key: null });
}
const leafBounds = (b) => [[b[2], b[1]], [b[0], b[3]]];   // [N, W, S, E] -> [[S, W], [N, E]]
function drawHdMaps() {
  if (typeof L === "undefined") return;
  const m = (S.hd && S.hd.maps) || {};
  const t = m.traffic, w = m.weather;
  $("trafficFig").hidden = !t; $("weatherFig").hidden = !w;
  if (t && t.grid) {
    const key = JSON.stringify(t.grid), lm = leafletMap("traffic");
    $("trafficTime").textContent = `as of ${fmtTtn(t.time)}`;
    if (lm.key !== key) {
      lm.key = key;
      // stitch the tiles, and make their flat background see-through so the map shows under the roads
      const imgs = t.grid.flat().map((id) => new Promise((ok) => { const i = new Image(); i.onload = () => ok(i); i.onerror = () => ok(null); i.src = `/api/hd/lot/${id}`; }));
      Promise.all(imgs).then((list) => {
        if (lm.key !== key) return;
        const first = list.find(Boolean); if (!first) return;
        const tw = first.naturalWidth, th = first.naturalHeight, cv = document.createElement("canvas");
        cv.width = tw * t.cols; cv.height = th * t.rows;
        const g = cv.getContext("2d");
        list.forEach((im, i) => { if (im) g.drawImage(im, (i % t.cols) * tw, Math.floor(i / t.cols) * th, tw, th); });
        if (t.bg) {
          const d = g.getImageData(0, 0, cv.width, cv.height), p = d.data;
          for (let i = 0; i < p.length; i += 4)
            if (Math.abs(p[i] - t.bg[0]) + Math.abs(p[i + 1] - t.bg[1]) + Math.abs(p[i + 2] - t.bg[2]) < 24) p[i + 3] = 0;
          g.putImageData(d, 0, 0);
        }
        if (lm.overlay) lm.map.removeLayer(lm.overlay);
        lm.overlay = L.imageOverlay(cv.toDataURL(), leafBounds(t.bounds), { opacity: 0.95 }).addTo(lm.map);
        lm.map.fitBounds(leafBounds(t.bounds));
      });
    }
  }
  if (w && w.id != null) {
    const key = String(w.id), lm = leafletMap("weather");
    $("weatherTime").textContent = `as of ${fmtTtn(w.time)}`;
    if (lm.key !== key) {
      lm.key = key;
      if (lm.overlay) lm.map.removeLayer(lm.overlay);
      lm.overlay = L.imageOverlay(`/api/hd/lot/${w.id}`, leafBounds(w.bounds), { opacity: 0.8 }).addTo(lm.map);
      lm.map.fitBounds(leafBounds(w.bounds));
    }
    const lg = $("weatherLegend"); lg.innerHTML = "";
    for (const [name, cols] of Object.entries(w.legend || {})) {
      const span = document.createElement("span"); span.textContent = name === "mixice" ? "Mixed / ice" : name[0].toUpperCase() + name.slice(1);
      lg.append(span);
      for (const c of cols) { const i = document.createElement("i"); i.style.background = `rgb(${c.join(",")})`; i.style.marginRight = "2px"; lg.append(i); }
    }
  }
}

// ------------------------------------------------------------- false-PI overrides (admin)
function renderOverrides() {
  const r = S.rds, st = S.state;
  $("ovWhat").textContent = r.pi && st ? `PI ${r.pi} on ${fmtMHz(st.freq, 1)}` : "tune a station with RDS first";
  $("ovSet").disabled = $("ovClear").disabled = !(r.pi && st);
  const ul = $("ovList"); ul.innerHTML = "";
  for (const o of S.overrides) {
    const li = document.createElement("li");
    li.textContent = `${(o.freq_khz / 1000).toFixed(1)}  ${o.pi} \u2192 ${o.call}`;
    ul.appendChild(li);
  }
}
$("ovForm").onsubmit = (e) => {
  e.preventDefault();
  const call = $("ovCall").value.trim().toUpperCase();
  if (!call || !S.rds.pi) return;
  send({ type: "admin", action: "pi_override", freq: S.state.freq / 1e6, pi: S.rds.pi, call });
  $("ovCall").value = "";
};
$("ovClear").onclick = () => S.rds.pi && send({ type: "admin", action: "pi_override", freq: S.state.freq / 1e6, pi: S.rds.pi, call: null });

// ------------------------------------------------------------- log
function timeStr(ts) {
  const d = new Date(ts * 1000), now = new Date();
  const hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === now.toDateString() ? hm : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${hm}`;
}
// log rows: by frequency and PI, or by call sign for stations identified only by HD Radio
const logKey = (e) => `${e.freq_khz}|${e.pi || "HD:" + e.call}`;
function renderLog(flashKey) {
  const body = document.querySelector("#log tbody"); body.innerHTML = "";
  $("logActHead").hidden = !S.admin;
  const onlyNew = $("onlyNew").checked;
  const rows = [...S.log.values()].sort((a, b) => b.first_heard - a.first_heard)
    .filter((e) => !onlyNew || e.first_heard >= S.sessionStart);
  for (const e of rows) {
    const tr = document.createElement("tr");
    const key = logKey(e);
    if (e.first_heard >= S.sessionStart) tr.classList.add("isnew");
    if (key === flashKey) tr.classList.add("flash");
    const cells = [timeStr(e.first_heard), (e.freq_khz / 1000).toFixed(1), e.pi || "HD", e.call || "", e.ps || "",
      [e.station, e.city, e.itu].filter(Boolean).join(", "), e.dist_km != null ? Math.round(e.dist_km * KM_MI) : "", e.hits];
    cells.forEach((v, i) => {
      const td = document.createElement("td"); td.textContent = v;
      if (i >= 6) td.className = "num"; if (i === 1 || i === 2) td.classList.add("mono");
      if (i === 2 && !e.pi) td.title = "Identified by the call sign its HD Radio signal announces (no RDS PI yet)";
      if (i === 2 && e.pi_call) {
        td.classList.add("falsepi"); td.textContent = `${v} \u26a0`;
        td.title = `False PI: decodes to ${e.pi_call}, but the station is ${e.call}`;
      }
      tr.appendChild(td);
    });
    tr.title = e.rt ? `RT: ${e.rt}` : "Tune to this station";
    tr.onclick = () => tune(e.freq_khz * 1000);
    if (S.admin) {
      const td = document.createElement("td");
      const btn = document.createElement("button");
      btn.type = "button"; btn.className = "ghost rowdel"; btn.title = "Remove this log entry";
      btn.textContent = "×";
      btn.onclick = (ev) => {
        ev.stopPropagation();
        if (confirm(`Remove ${e.call || e.pi || "this entry"} at ${(e.freq_khz / 1000).toFixed(1)} MHz from the log?`)) {
          send({ type: "admin", action: "delete_log", freq_khz: e.freq_khz, pi: e.pi ?? null });
        }
      };
      td.appendChild(btn);
      tr.appendChild(td);
    }
    body.appendChild(tr);
  }
  $("logEmpty").hidden = rows.length > 0;
  const n = [...S.log.values()].filter((e) => e.first_heard >= S.sessionStart).length;
  $("logCount").textContent = `${S.log.size} stations${n ? `, ${n} new this session` : ""}`;
}
$("onlyNew").onchange = () => renderLog();

// ------------------------------------------------------------- chat / admin
function addChat(m) {
  const box = $("chat"), row = document.createElement("div"), who = document.createElement("span");
  who.className = "who" + (m.admin ? " admin" : ""); who.textContent = m.nick;
  row.appendChild(who); row.appendChild(document.createTextNode(m.text));
  box.appendChild(row); while (box.children.length > 60) box.firstChild.remove();
  box.scrollTop = box.scrollHeight;
}
$("nick").value = load("nick") || "";
$("chatForm").onsubmit = (e) => {
  e.preventDefault(); const t = $("chatIn").value.trim(); if (!t) return;
  store("nick", $("nick").value); send({ type: "chat", nick: $("nick").value, text: t }); $("chatIn").value = "";
};

$("adminBtn").onclick = () => {
  if (S.admin) { openAdminDlg(); return; }
  $("authMsg").textContent = ""; $("authDlg").showModal(); $("pw").focus();
};
$("authForm").onsubmit = (e) => {
  if (e.submitter && e.submitter.value === "cancel") return;
  e.preventDefault(); send({ type: "auth", password: $("pw").value });
};

// ------------------------------------------------------------- admin dialog (controls / stats)
function openAdminDlg() {
  $("adminDlg").showModal();
  if (!$("adminPaneStats").hidden) send({ type: "admin", action: "stats" });
}
function showAdminTab(which) {
  const onStats = which === "stats";
  $("adminPaneControls").hidden = onStats; $("adminPaneStats").hidden = !onStats;
  $("adminTabControls").classList.toggle("tabon", !onStats);
  $("adminTabStats").classList.toggle("tabon", onStats);
  if (onStats) send({ type: "admin", action: "stats" });
}
$("adminTabControls").onclick = () => showAdminTab("controls");
$("adminTabStats").onclick = () => showAdminTab("stats");
$("statsRefresh").onclick = () => send({ type: "admin", action: "stats" });

function renderStats(m) {
  const up = (s) => { const h = Math.floor(s / 3600), mi = Math.floor((s % 3600) / 60); return h ? `${h}h ${mi}m` : `${mi}m`; };
  const kb = (n) => n < 1024 ? `${Math.round(n)} KB` : `${(n / 1024).toFixed(1)} MB`;
  const rows = [];
  rows.push(`<h3>Receiver</h3><table>
    <tr><td>Uptime</td><td>${up(m.uptime_s)}</td></tr>
    <tr><td>SDR overflows (samples lost)</td><td>${m.overflows_total}${m.overflows_per_s != null ? ` (${m.overflows_per_s}/s)` : ""}</td></tr>
    <tr><td>RDS</td><td>${m.rds.available ? `${m.rds.groups} groups decoded` + (m.rds.bler != null ? `, BLER ${m.rds.bler}` : "") : (m.rds.error || "unavailable")}</td></tr>
    <tr><td>HD Radio</td><td>${m.hd.available ? "available" : (m.hd.error || "unavailable")}</td></tr>
    <tr><td>Idle scanning</td><td>${m.idle_scanning ? "yes, right now" : "no"}</td></tr>
    <tr><td>Transmitter DB</td><td>${m.db.fmdx} from maps.fmdx.org, ${m.db.fcc} from the FCC</td></tr>
  </table>`);
  rows.push(`<h3>Listeners (${m.listeners.length})</h3><table>
    <tr><th>Who</th><th>Codec</th><th>Connected</th><th>Sent</th><th>Dropped</th></tr>
    ${m.listeners.map((l) => `<tr><td>${l.nick || l.ip}</td><td>${l.codec}</td><td>${up(l.connected_s)}</td>` +
      `<td>${kb(l.kb_sent)}</td><td>${l.dropped}</td></tr>`).join("") || `<tr><td colspan="5">none</td></tr>`}
  </table>
  <div class="small">Total sent: ${kb(m.bytes_total / 1024)}${m.bytes_per_s != null ? ` (${kb(m.bytes_per_s / 1024)}/s)` : ""}; dropped: ${m.dropped_total}</div>`);
  $("statsBody").innerHTML = rows.join("");
  $("statsAge").textContent = `as of ${new Date().toLocaleTimeString()}`;
}
$("scanBtn").onclick = () => send({ type: "admin", action: S.state.scanning ? "scan_stop" : "scan_start" });
$("lockBtn").onclick = () => send({ type: "admin", action: "lock", on: !S.state.locked });
$("optBtn").onclick = () => send({ type: "optimize" });
$("calBtn").onclick = () => send({ type: "admin", action: "calibrate" });
$("recBtn").onclick = () => {
  if ($("recBtn").disabled) return;
  const secs = Math.max(2, Math.min(120, parseInt($("recSecs").value, 10) || 20));
  $("recBtn").disabled = true;
  $("recBtn").textContent = "Recording…";
  send({ type: "admin", action: "record", seconds: secs });
};
function recDone() { $("recBtn").disabled = false; $("recBtn").textContent = "Record"; }
function ago(ts) {
  const m = Math.round((Date.now() / 1000 - ts) / 60);
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 48 * 60 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} days ago`;
}
// ------------------------------------------------------------- propagation radar
// Blips sit where the propagation is: tropo duct midpoints and Es cloud midpoints, within 1200 km.
function propSectors(blips, weight) {             // strongest compass direction(s), 16 points, smoothed
  const h = new Array(16).fill(0);
  for (const b of blips) h[Math.round(b.brg / 22.5) % 16] += weight(b);
  const sm = h.map((v, i) => v + 0.5 * (h[(i + 15) % 16] + h[(i + 1) % 16]));
  const best = sm.indexOf(Math.max(...sm));
  return compassPoint(best * 22.5);
}
// One ray per open direction (16 compass points), reaching as far as DX would come from:
// tropo out to the far end of the duct paths, Es to the one-hop skip (twice the cloud's distance).
function propRays(kind, sub) {
  const p = S.prop || {};
  let blips = (kind === "tropo" ? p.tropo : p.es) || [];
  if (kind === "tropo" && sub) blips = blips.filter((b) => (b.kind || "enhanced") === sub);
  const bins = new Map();
  for (const b of blips) {
    const k = Math.round(b.brg / 22.5) % 16, e = bins.get(k) || { x: 0, y: 0, w: 0, reach: [], fm: false, n: 0 };
    const w = kind === "tropo" ? b.path_km : b.muf, a = b.brg * Math.PI / 180;
    e.x += Math.sin(a) * w; e.y += Math.cos(a) * w; e.w += w; e.n++;
    e.reach.push(kind === "tropo" ? (b.reach != null ? b.reach : b.km + b.path_km / 2) : Math.min(2300, 2 * b.km));
    e.fm = e.fm || b.muf >= 88;
    bins.set(k, e);
  }
  return [...bins.values()].map((e) => ({
    brg: (Math.atan2(e.x, e.y) * 180 / Math.PI + 360) % 360, w: e.w, n: e.n, fm: e.fm,
    // tropo: the farthest path's end; Es: the median skip (single spots can be odd)
    km: kind === "tropo" ? Math.max(...e.reach) : e.reach.sort((a, b) => a - b)[Math.floor(e.reach.length / 2)],
  })).sort((a, b) => b.w - a.w);
}
const fmtMi = (km) => `${Math.round(km * KM_MI / 10) * 10 >= 1000 ? (Math.round(km * KM_MI / 10) * 10).toLocaleString() : Math.round(km * KM_MI / 10) * 10} mi`;

function renderProp() {
  const p = S.prop, box = $("prop");
  box.hidden = !p;
  if (!p) return;
  const tro = p.tropo || [], es = p.es || [], proven = p.es_proven || [];
  const lt = $("propTropo"), le = $("propEs");
  lt.className = "propline" + (tro.length ? " tropo" : "");
  // tropo: only long 2 m paths running close by count (see prop.py)
  if (p.errors && p.errors.tropo && !tro.length) { lt.innerHTML = "<b>TROPO</b>feed unavailable"; lt.title = ""; }
  else if (!tro.length) {
    lt.innerHTML = "<b>TROPO</b>dead";
    lt.title = "No tropo paths from your area, and no long paths passing near you";
  }
  else {
    // the radar canvas itself already carries each individual direction and distance (color-coded,
    // with a hover tooltip per ray) -- this line is just the headline state, not a second copy of
    // that list. It does keep the farthest reach, though: "local" can still mean real paths out to
    // 150-200+ mi (semi-local DX range), and leaving that number out made it read as "nothing much".
    const enh = propRays("tropo", "enhanced"), loc = propRays("tropo", "local");
    const reach = (rs) => fmtMi(Math.max(...rs.map((r) => r.km)));
    lt.innerHTML = enh.length
      ? `<b>TROPO</b>enhanced, to ${reach(enh)}` + (loc.length ? ` \u00b7 local too` : "")
      : `<b>TROPO</b>local, to ${reach(loc)}`;
    lt.title = "Enhanced: 2 m APRS paths of 400+ km passing near you (both ends count). Local: 150+ km paths with an end " +
      `within ${p.proven_mi || 100} mi of you, toward the far end.\n` +
      tro.map((b) => `${b.kind === "local" ? "local" : "enhanced"} ${b.label}: ${fmtMi(b.path_km)} path, ${compassPoint(b.brg)} ${fmtMi(b.km)}`).join("\n");
  }
  // Es: proven (FM logged with an end near here) > potential (an Es path with an end near here)
  //     > possible (an FM-capable cloud in reach) > below FM > dead
  const near = p.proven_mi || 100, pot = p.es_potential || [];
  const muf = p.na_muf ? ` \u00b7 NA MUF ~${p.na_muf.mhz} MHz` : "";
  const fm = es.filter((b) => b.muf >= 88);
  const st = p.es_state || (proven.length ? "proven" : pot.length ? "potential" : fm.length ? "possible" : es.length ? "below" : "dead");
  le.className = "propline" + (st !== "dead" ? " es" : "");
  // same here: direction/distance is on the radar itself (hover a ray for it); keep only what
  // the radar can't show -- which station, which band, how high the skip currently reaches
  if (st === "proven") {
    const top = proven[0];
    le.innerHTML = `<b>Es</b>FM proven (${top.freq.toFixed(1)} ${top.call || top.program}` +
      `${top.end === "tx" ? " from here, heard far off" : top.city ? " " + top.city : ""})` + muf;
    le.classList.add("fm", "proven");
  } else if (st === "potential") {
    const top = pot[0];
    le.innerHTML = `<b>Es</b>potential (${top.band} path from your area, MUF ~${top.muf})` + muf;
    le.classList.add(top.muf >= 88 ? "fm" : "pot");
  } else if (st === "possible") {
    le.innerHTML = `<b>Es</b>FM possible` + muf;
  } else if (st === "below") {
    const best = Math.min(150, Math.max(...es.map((b) => b.muf)));
    le.innerHTML = `<b>Es</b>below FM, MUF ~${best} MHz here` + muf;
  } else if (p.errors && p.errors.es && p.errors.spots) {
    le.innerHTML = "<b>Es</b>feeds unavailable";
  } else {
    le.innerHTML = "<b>Es</b>dead" + muf;
  }
  le.title = st === "proven" ? `FM broadcast Es logged with an end within ${near} mi of here (FMLIST):\n` +
      proven.slice(0, 8).map((x) => `${x.freq.toFixed(1)} ${x.call || x.program}, ${x.city}: ${compassPoint(x.brg)} ${fmtMi(x.km)}` +
        `${x.end === "tx" ? " (from here, logged by " + x.rx + ")" : " (logged by " + x.rx + ")"}, ${Math.round(x.age / 60)} min ago`).join("\n")
    : st === "potential" ? `Es paths with an end within ${near} mi of here (DX cluster):\n` +
      pot.slice(0, 8).map((x) => `${x.band} ${compassPoint(x.brg)} ${fmtMi(x.km)}, MUF ~${x.muf} MHz, ${Math.round(x.age / 60)} min ago`).join("\n")
    : `Proven: FM Es logged with an end within ${near} mi of here (FMLIST). Potential: an Es path from your area on 6 m, 4 m or 2 m ` +
      "(DX cluster). Possible: an FM-capable cloud in reach. NA MUF: estimated from North American Es paths.";
  esAlert(st, p);
  $("propSrc").textContent = "Tropo via vhf.dxview.org \u00b7 Es via FMLIST, DX cluster (DXHeat)" +
    (p.updated ? ` \u00b7 ${ago(p.updated)}` : "");
  drawRadar();
}
// Es alerts: when the state rises to potential or proven (bell toggle; remembered per browser)
const ES_RANK = { dead: 0, below: 1, possible: 2, potential: 3, proven: 4 };
function esAlert(st, p) {
  const rank = ES_RANK[st] || 0, prev = S.esRank;
  S.esRank = rank;
  if (load("esAlerts") !== "1" || rank < 3) return;
  // on page load, only if this state hasn't been announced in the last half hour
  const last = +(load("esAlerted") || 0), lastRank = +(load("esAlertedRank") || 0);
  if (prev != null ? rank <= prev : (Date.now() - last < 30 * 60e3 && rank <= lastRank)) return;
  store("esAlerted", String(Date.now())); store("esAlertedRank", String(rank));
  const msg = $("propEs").textContent.replace(/^Es/, "Es: ");
  toast(msg, 8000);
  try {                                                       // a short two-tone chime
    const ctx = Audio.ctx || new (window.AudioContext || window.webkitAudioContext)();
    [880, rank === 4 ? 1320 : 1100].forEach((f, i) => {
      const o = ctx.createOscillator(), g = ctx.createGain(), t0 = ctx.currentTime + i * 0.18;
      o.frequency.value = f; g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(0.15, t0 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.16); o.connect(g).connect(ctx.destination); o.start(t0); o.stop(t0 + 0.18);
    });
  } catch (e) { /* no audio: the toast and notification still show */ }
  if ("Notification" in window && Notification.permission === "granted")
    try { new Notification(st === "proven" ? "FM Es proven" : "Es potential", { body: msg, tag: "fmdx-es" }); } catch (e) {}
}
$("esBell").onclick = async () => {
  const on = load("esAlerts") !== "1";
  store("esAlerts", on ? "1" : "0"); renderBell();
  if (on && "Notification" in window && Notification.permission === "default") { try { await Notification.requestPermission(); } catch (e) {} }
  if (on) toast("Es alerts on: you'll be told when Es paths from your area turn up (potential) or FM is logged (proven)");
};
function renderBell() {
  const on = load("esAlerts") === "1";
  $("esBell").setAttribute("aria-pressed", on); $("esBell").textContent = on ? "\ud83d\udd14" : "\ud83d\udd15";
  $("esBell").title = on ? "Es alerts on (click to turn off)" : "Es alerts off: click to be told when Es paths from your area turn up or FM is logged nearby";
}
renderBell();

// proven FM Es: one line per direction, out to the farthest logged station that way
function provenRays() {
  const bins = new Map();
  for (const x of (S.prop && S.prop.es_proven) || []) {
    const k = Math.round(x.brg / 22.5) % 16, e = bins.get(k) || { brg: x.brg, km: 0, n: 0 };
    e.km = Math.max(e.km, x.km); e.n++; bins.set(k, e);
  }
  return [...bins.values()].sort((a, b) => b.n - a.n);
}
function drawRadar() {
  const p = S.prop, cv = $("radar");
  if (!p || $("prop").hidden) return;
  const css = getComputedStyle(document.documentElement), col = (n) => css.getPropertyValue(n).trim();
  const dpr = window.devicePixelRatio || 1, W = 112;
  if (cv.width !== W * dpr) { cv.width = cv.height = W * dpr; }
  const g = cv.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, W);
  const c = W / 2, R = c - 8, MAX_MI = 1500;
  const rad = (km) => R * Math.sqrt(Math.min(1, km * KM_MI / MAX_MI));          // distance -> pixels
  const at = (brg, px) => { const a = (brg - 90) * Math.PI / 180; return [c + Math.cos(a) * px, c + Math.sin(a) * px]; };
  const ray = (brg, color, w, px = R) => { const [x, y] = at(brg, px); g.strokeStyle = color; g.lineWidth = w;
    g.beginPath(); g.moveTo(c, c); g.lineTo(x, y); g.stroke(); };
  const dot = (x, y, r, fill) => { g.fillStyle = fill; g.beginPath(); g.arc(x, y, r, 0, 2 * Math.PI); g.fill(); };
  // scope: face, range rings (labelled, in miles), cardinal ticks
  g.fillStyle = "rgba(126,240,227,.03)"; g.beginPath(); g.arc(c, c, R, 0, 2 * Math.PI); g.fill();
  g.strokeStyle = col("--phos-ghost"); g.lineWidth = 1;
  g.beginPath(); g.arc(c, c, R, 0, 2 * Math.PI); g.stroke();
  for (let d = 0; d < 360; d += 90) ray(d, col("--phos-ghost"), 1);
  g.font = "8px system-ui, sans-serif"; g.textAlign = "left"; g.textBaseline = "middle";
  for (const mi of [250, 500, 1000]) {
    const r = rad(mi / KM_MI);
    g.strokeStyle = col("--phos-ghost"); g.setLineDash([2, 3]); g.beginPath(); g.arc(c, c, r, 0, 2 * Math.PI); g.stroke(); g.setLineDash([]);
    const [x, y] = at(135, r); g.fillStyle = col("--phos-mid"); g.fillText(mi >= 1000 ? "1k" : String(mi), x + 1, y + 1);
  }
  g.fillStyle = col("--phos-mid"); g.font = "600 9px system-ui, sans-serif"; g.textAlign = "center"; g.textBaseline = "middle";
  g.fillText("N", c, 4);
  // antenna beam
  const ant = S.antenna || {};
  if (ant.heading != null) {
    const a0 = (ant.heading - ant.beamwidth / 2 - 90) * Math.PI / 180, a1 = (ant.heading + ant.beamwidth / 2 - 90) * Math.PI / 180;
    g.fillStyle = "rgba(255,181,71,.13)"; g.beginPath(); g.moveTo(c, c); g.arc(c, c, R, a0, a1); g.closePath(); g.fill();
    ray(ant.heading, "rgba(255,181,71,.7)", 1.5);
  }
  // rays out to the distance DX would come from (square-root scale, so 200 mi tropo and 1,400 mi Es
  // both read), tipped with a dot
  // tropo: solid blue. Es: dashed red where possible, faint where below FM, solid bright red where proven
  for (const r of propRays("tropo", "local")) {                     // local tropo: thin dashed blue
    const len = rad(r.km);
    g.globalAlpha = 0.85; g.setLineDash([4, 3]); ray(r.brg, col("--tropo"), 1.4, len); g.setLineDash([]);
    const [x, y] = at(r.brg, len); dot(x, y, 2, col("--tropo")); g.globalAlpha = 1;
  }
  for (const [kind, minA] of [["tropo", 0.45], ["es", 0.6]]) {
    const rs = propRays(kind, kind === "tropo" ? "enhanced" : undefined), top = Math.max(1e-9, ...rs.map((r) => r.w));
    g.lineCap = "round";
    for (const r of rs) {
      const strong = kind === "es" ? r.fm : true;
      const len = rad(r.km);
      g.globalAlpha = strong ? Math.max(minA, Math.min(1, 0.35 + 0.65 * r.w / top)) : 0.3;
      g.shadowBlur = strong ? 5 : 0; g.shadowColor = col(`--${kind}`);
      if (kind === "es" && strong) g.setLineDash([1.5, 3]);       // possible: dotted
      ray(r.brg, col(`--${kind}`), strong ? 2 : 1.2, len);
      g.setLineDash([]);
      const [x, y] = at(r.brg, len); dot(x, y, strong ? 2.4 : 1.6, col(`--${kind}`));
      g.globalAlpha = 1;
    }
    g.shadowBlur = 0;
  }
  for (const x of (p.es_potential || [])) {                       // potential: dashed, toward the path's far end
    const len = rad(x.km);
    g.globalAlpha = 0.9; g.setLineDash([5, 3]); ray(x.brg, col("--es"), 2.2, len); g.setLineDash([]);
    const [px, py] = at(x.brg, len); dot(px, py, 2.4, col("--es")); g.globalAlpha = 1;
  }
  for (const r of provenRays()) {
    const len = rad(r.km);
    g.shadowBlur = 7; g.shadowColor = col("--es");
    ray(r.brg, col("--es"), 3, len);
    const [x, y] = at(r.brg, len); dot(x, y, 3.2, col("--es"));
    g.shadowBlur = 0;
  }
  dot(c, c, 2, col("--phos"), false);                    // you
}
setInterval(() => { if (S.prop) renderProp(); }, 60_000);
// hover the radar: name the nearest line and how far it reaches
$("radar").onmousemove = (e) => {
  const cv = $("radar"), b = cv.getBoundingClientRect();
  const x = e.clientX - b.left - b.width / 2, y = e.clientY - b.top - b.height / 2;
  const brg = (Math.atan2(x, -y) * 180 / Math.PI + 360) % 360;
  let best = null;
  for (const r of provenRays()) {
    const d = angDiff(r.brg, brg); if (d <= 15 && (!best || d < best.d)) best = { d, kind: "proven", r };
  }
  for (const kind of ["tropo", "es"]) for (const r of propRays(kind)) {
    const d = angDiff(r.brg, brg); if (d <= 15 && (!best || d < best.d - 3)) best = { d, kind, r };
  }
  cv.title = !best ? "Lines point where the band is open and reach as far as DX would come from. Rings: 250, 500, 1000 mi. " +
      "Blue: tropo. Red: Sporadic E (solid: FM logged nearby; dashed: FM possible; faint: below FM)."
    : best.kind === "proven" ? `Sporadic E ${compassPoint(best.r.brg)} (${Math.round(best.r.brg)}\u00b0): FM logged near here, out to ${fmtMi(best.r.km)}`
    : `${best.kind === "es" ? "Sporadic E" : "Tropo"} ${compassPoint(best.r.brg)} (${Math.round(best.r.brg)}\u00b0): ` +
      `out to ~${fmtMi(best.r.km)}${best.kind === "es" ? (best.r.fm ? ", FM possible" : ", below FM") : ""}`;
};   // keep "n min ago" honest

function renderCalib() {
  const c = S.calib, ppm = S.state && S.state.ppm;
  const sign = (v) => (v >= 0 ? "+" : "") + v.toFixed(2);
  $("calInfo").textContent = c
    ? `Frequency correction ${sign(c.ppm)} ppm, calibrated ${ago(c.time)} on ${c.freq_mhz.toFixed(3)} MHz (residual ${c.residual_hz} Hz)`
    : `Frequency correction ${ppm != null ? sign(ppm) + " ppm" : "--"}, not calibrated yet` +
      (S.hello ? ` (automatic, against ${(+S.hello.calib_freq).toFixed(3)} MHz)` : "");
}
function buildGains(list) {
  const g = $("gain"); g.innerHTML = "";
  for (const v of list) g.add(new Option(`${v} dB`, String(v)));
}
$("gain").onchange = (e) => { if (e.target.value !== "auto") send({ type: "gain", gain: +e.target.value }); };
$("dbBtn").onclick = () => { send({ type: "admin", action: "refresh_db" }); toast("Downloading transmitter data in the background"); };
$("clearBtn").onclick = () => { if (confirm("Delete every log entry? This can't be undone.")) send({ type: "admin", action: "clear_log" }); };

// ------------------------------------------------------------- websocket
function onMessage(ev) {
  if (ev.data instanceof ArrayBuffer) {
    const u = new Uint8Array(ev.data), kind = u[0];
    if (kind === 1) onFft(u.subarray(1));
    else if (kind === 2) Audio.opus(u.subarray(1));
    else if (kind === 3) Audio.pcm(ev.data.slice(1));
    return;
  }
  const m = JSON.parse(ev.data);
  switch (m.type) {
    case "hello":
      S.hello = m; S.fs = m.fs; S.fftFloor = m.fft_floor; S.band = m.band; S.modes = m.modes; S.state = m.state;
      document.title = m.title; $("title").textContent = m.title;
      $("qth").textContent = m.qth_set ? `Receiver: ${[m.qth, m.qth_pos && m.qth_pos.map((v) => v.toFixed(3)).join(", ")].filter(Boolean).join("  \u00b7  ")}`
        : "Receiver location not set";
      S.hd = m.hd; S.overrides = m.overrides || [];
      send({ type: "fft", on: S.showSpec || S.showWf });
      if (S.program != null) send({ type: "program", program: S.program });   // keep the choice across reconnects
      $("adminBtn").hidden = !m.admin_enabled; $("chatbox").hidden = !m.chat_enabled;
      $("listeners").textContent = `${m.listeners} listening`;
      $("dbInfo").textContent = `Transmitter data: ${m.db.fmdx} from maps.fmdx.org, ${m.db.fcc} from the FCC`;
      buildModes(); buildGains(m.gains || []); S.rds = m.rds || {}; S.tx = m.tx; S.calib = m.calib;
      S.nearby = m.nearby; S.antenna = m.antenna; S.prop = m.prop; renderProp();
      renderGainRange(m.fm_gain_range);
      renderIdleScanConfig(m.idle_scan); renderIdleScanning(m.idle_scanning);
      S.log.clear(); for (const e of m.log) S.log.set(logKey(e), e);
      $("chat").innerHTML = ""; for (const c of m.chat) addChat(c);
      resize(); renderState(); renderRds(); renderTx(); renderLog(); renderHd(); renderAntenna();
      if (!S.autoTried) { S.autoTried = true; if (load("audioOff") !== "1" && !Audio.playing) Audio.start(true); }
      break;
    case "hd": S.hd = m.hd; renderHd(); renderDist(); break;
    case "nearby": S.nearby = m; renderNearby(); break;
    case "antenna": S.antenna = m.antenna; renderAntenna(); drawRadar(); break;
    case "fm_gain_range": renderGainRange(m); break;
    case "idle_scan_config": renderIdleScanConfig(m); break;
    case "idle_scan_progress":
      renderIdleScanning(true);
      $("idleScanProgress").textContent = `${m.done}/${m.total}: ${m.freq.toFixed(1)} MHz` +
        (m.swept ? " (relearning gain)" : "");
      break;
    case "idle_scan_done":
      renderIdleScanning(false);
      toast(`Idle scan done: ${m.visited}/${m.total} channels`);
      break;
    case "prop": S.prop = m; renderProp(); break;
    case "program": S.program = m.program; renderHd(); break;
    case "overrides": S.overrides = m.overrides; renderOverrides(); break;
    case "state": S.state = m; renderState(); break;
    case "rds": S.rds = m; renderRds(); if (!S.tx) renderTx(); break;
    case "tx": S.tx = m.tx; renderTx(); renderRdsDetails(); break;
    case "meter": renderMeter(m); break;
    case "log_entry": {
      const e = m.entry, key = logKey(e); S.log.set(key, e);
      if (e.was_hd) S.log.delete(logKey({ ...e, pi: null }));        // RDS confirmed an HD-only entry
      renderLog(e.new ? key : null);
      if (e.new) toast(`New: ${(e.freq_khz / 1000).toFixed(1)} ${e.call || e.pi}${e.city ? ", " + e.city : ""}`);
      break;
    }
    case "log": S.log.clear(); for (const e of m.entries) S.log.set(logKey(e), e); renderLog(); break;
    case "fmlist_logged":
      toast(`FMLIST: logged ${m.call || "station"} (${(m.freq_khz / 1000).toFixed(1)}, ${Math.round(m.dist_km)} km) as ${m.propa}`);
      break;
    case "listeners": $("listeners").textContent = `${m.n} listening`; break;
    case "chat": addChat(m); break;
    case "stats": renderStats(m); break;
    case "auth":
      if (m.ok) { S.admin = true; $("authDlg").close(); openAdminDlg(); renderState(); renderNearby(); renderLog(); toast("Signed in as admin"); }
      else $("authMsg").textContent = "That password didn't match.";
      break;
    case "optimize": {
      const b = $("scanBanner"); b.hidden = false;
      b.textContent = `Optimizing gain: trying ${m.gain} dB (${m.done + 1} of ${m.total})`;
      break;
    }
    case "calibrate": {
      const b = $("scanBanner"); b.hidden = false;
      b.textContent = `Calibrating the tuner against ${m.freq.toFixed(3)} MHz (a few seconds)`;
      break;
    }
    case "calibrate_done":
      $("scanBanner").hidden = true; S.calib = m.calib; renderCalib();
      if (m.error) toast(`Calibration failed: ${m.error}`, 6000);
      else toast(`Tuner calibrated: ${m.calib.ppm >= 0 ? "+" : ""}${m.calib.ppm.toFixed(2)} ppm (was ${m.calib.measured_hz >= 0 ? "+" : ""}${m.calib.measured_hz} Hz off at ${m.calib.freq_mhz.toFixed(3)})`, 6000);
      break;
    case "optimize_done":
      $("scanBanner").hidden = true;
      toast(m.error ? `Gain optimizer failed (${m.error}); gain left at ${m.gain}`
        : `Gain set to ${m.gain} dB: the most it can use without overloading` + (m.reason ? ` (${m.reason})` : ""), 8000, false);
      break;
    case "scan": { const b = $("scanBanner"); b.hidden = false; b.textContent = `Scanning: ${m.freq.toFixed(1)} MHz`; break; }
    case "scan_done": {
      $("scanBanner").hidden = true;
      const n = m.results.filter((r) => r.pi).length;
      toast(`${m.cancelled ? "Scan stopped" : "Scan finished"}: ${m.results.length} active channels, ${n} with RDS`, 6000);
      break;
    }
    case "db": S.hello && (S.hello.db = m); $("dbInfo").textContent = `Transmitter data: ${m.fmdx} from maps.fmdx.org, ${m.fcc} from the FCC`; renderTx(); break;
    case "record_ready": {
      recDone();
      const a = document.createElement("a");
      a.href = m.url; a.download = m.filename;
      document.body.appendChild(a); a.click(); a.remove();
      toast("Recording ready — download starting");
      break;
    }
    case "error": toast(m.msg); recDone(); break;
  }
}

async function connect() {
  S.codec = await pickCodec();
  const url = `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;
  ws = new WebSocket(url); ws.binaryType = "arraybuffer";
  ws.onopen = () => {
    $("conn").textContent = "Connected"; $("conn").className = "pill on";
    send({ type: "hello", codec: S.codec, page_load: !S.helloSent });   // reconnects aren't page loads
    S.helloSent = true;
    if (S.admin) S.admin = false, $("adminDlg").close();   // re-auth after a reconnect
  };
  ws.onmessage = onMessage;
  ws.onclose = () => {
    $("conn").textContent = "Reconnecting"; $("conn").className = "pill off";
    setTimeout(connect, 2000);
  };
}

// ------------------------------------------------------------- SNR meter: a needle movement, 0-60 dB
const METER_MAX = 60, METER_SWEEP = 55;                 // +/-55 degrees either side of vertical
function meterAngle(v) { return -METER_SWEEP + 2 * METER_SWEEP * v / METER_MAX; }
function buildMeter() {
  const svg = $("smeter"), ns = "http://www.w3.org/2000/svg", cx = 80, cy = 78, r = 58;
  const pt = (deg, rad) => [cx + rad * Math.sin(deg * Math.PI / 180), cy - rad * Math.cos(deg * Math.PI / 180)];
  const el = (tag, attrs) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); svg.appendChild(e); return e; };
  const arc = (v0, v1, cls) => {
    const [x0, y0] = pt(meterAngle(v0), r), [x1, y1] = pt(meterAngle(v1), r);
    el("path", { d: `M${x0} ${y0} A${r} ${r} 0 0 1 ${x1} ${y1}`, class: cls });
  };
  arc(0, 50, "scale"); arc(50, METER_MAX, "scale red");
  for (let v = 0; v <= METER_MAX; v += 5) {
    const major = v % 10 === 0, [x0, y0] = pt(meterAngle(v), r), [x1, y1] = pt(meterAngle(v), r - (major ? 7 : 4));
    el("line", { x1: x0, y1: y0, x2: x1, y2: y1, class: "tick" + (v >= 50 ? " red" : "") });   // ticks hang inside the arc
    if (major) {
      const [tx, ty] = pt(meterAngle(v), r + 9);         // numbers outside, clear of the needle
      el("text", { x: tx, y: ty + 3, class: "lbl" + (v >= 50 ? " red" : "") }).textContent = v;
    }
  }
  el("line", { x1: cx, y1: cy, x2: cx, y2: cy - r + 1, id: "smNeedle", class: "needle" });
  el("circle", { cx, cy, r: 4, class: "pivot" });
}

// ------------------------------------------------------------- boot
(function init() {
  if (!$("smeter")) {        // a stale cached page from before an update: refresh the cached copy, then reload (once)
    let tried = null; try { tried = sessionStorage.getItem("staleReload"); } catch (e) {}
    if (!tried) {
      try { sessionStorage.setItem("staleReload", "1"); } catch (e) {}
      fetch("/", { cache: "reload" }).finally(() => location.reload());
    }
    return;
  }
  try { sessionStorage.removeItem("staleReload"); } catch (e) {}
  buildMeter();
  for (const k of ["wfMin", "wfRange"]) { const v = load(k); if (v != null) $(k).value = v; }
  $("showSpec").checked = load("showSpec") !== "0"; $("showWf").checked = load("showWf") !== "0";
  $("rdsBox").open = load("rdsOpen") === "1";
  $("hdDetails").open = load("hdOpen") === "1";
  $("scopeBox").open = load("scopeOpen") === "1";               // collapsed unless this listener opened it
  applyScope();
  buildLut();
  window.addEventListener("resize", resize);
  connect();
})();

// ------------------------------------------------------------- layout (compact / full)
function renderLayoutBtn() {
  if (!$("layoutBtn")) return;               // stale cached page (init is reloading it)
  $("layoutBtn").textContent = document.documentElement.classList.contains("compact") ? "Full view" : "Compact view";
}
if ($("layoutBtn")) $("layoutBtn").onclick = () => {
  window.fmdxSetLayout(document.documentElement.classList.contains("compact") ? "full" : "compact");
  renderLayoutBtn();
};
addEventListener("resize", renderLayoutBtn);
renderLayoutBtn();
