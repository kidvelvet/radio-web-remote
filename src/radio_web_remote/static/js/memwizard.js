// New memory channel wizard: a repeater, a split or a simplex channel, written
// into an empty channel. Steps: what it is, transmit, tone, name and check.
//
// The page checks what it can so mistakes show at the step that made them;
// the server checks everything again against the radio's own limits and
// refuses a channel that is not empty.

const $ = (id) => document.getElementById(id);

const MINUS = "−";
const STEPS = ["what", "tx", "tone", "name"];
const KIND_HINT = {
  repeater: "Transmits above or below the receive frequency by a fixed offset.",
  split: "Transmits on a frequency you enter, such as a DX station's split.",
  simplex: "Receives and transmits on the same frequency.",
};
const TONE_HINT = {
  off: "No tone.",
  tone: "Sends the tone when transmitting, as most repeaters need.",
  tsql: "Sends the tone, and opens receive only for signals carrying it.",
  dtcs: "Digital code squelch: sends the code, and opens receive only for it.",
};
const POLARITY_TEXT = { NN: "Normal, normal", NR: "Normal, reverse", RN: "Reverse, normal", RR: "Reverse, reverse" };

// "146.94", "146,94" or "146.940.000" (as the page shows frequencies): Hz, or null.
export function parseMHz(text) {
  let t = String(text || "").trim().replace(/,/g, ".").replace(/\s+/g, "");
  const dot = t.indexOf(".");
  if (dot >= 0) t = t.slice(0, dot + 1) + t.slice(dot + 1).replace(/\./g, "");
  if (!/^\d+(\.\d*)?$|^\.\d+$/.test(t)) return null;
  const hz = Math.round(parseFloat(t) * 1e6);
  return Number.isFinite(hz) && hz > 0 ? hz : null;
}

function fmtMHz(hz) {
  const s = (hz / 1e6).toFixed(6).replace(/0+$/, "");
  const [whole, frac = ""] = s.split(".");
  return `${whole}.${frac.padEnd(3, "0")}`;
}

function fmtShift(hz) {
  const a = Math.abs(hz);
  return a >= 1e6 ? `${+(a / 1e6).toFixed(4)} MHz` : `${+(a / 1e3).toFixed(1)} kHz`;
}

// A starting point for the repeater shift, from the US band plans. Only
// fills the fields until the user changes them.
export function defaultShift(hz) {
  if (hz >= 28_000_000 && hz <= 29_700_000) return { dir: "dup-", offset: 100_000 };
  if (hz >= 50_000_000 && hz <= 54_000_000) return { dir: "dup-", offset: 1_000_000 };
  if (hz >= 144_000_000 && hz <= 148_000_000) return { dir: hz >= 147_000_000 ? "dup+" : "dup-", offset: 600_000 };
  if (hz >= 420_000_000 && hz <= 450_000_000) return { dir: hz >= 447_000_000 ? "dup-" : "dup+", offset: 5_000_000 };
  if (hz >= 1_240_000_000 && hz <= 1_300_000_000) return { dir: "dup-", offset: 12_000_000 };
  return null;
}

function pressOne(selector, attr, value) {
  document.querySelectorAll(selector).forEach((b) => b.setAttribute("aria-pressed", String(b.dataset[attr] === value)));
}

export class MemoryWizard {
  // send(msg); state() -> latest radio state; channels() -> the list shown; fmtHz(hz) -> "146.940.000"
  constructor({ send, state, channels, fmtHz }) {
    this.send = send;
    this.state = state;
    this.channels = channels;
    this.fmtHz = fmtHz;
    this.dlg = $("memwiz");
    this.saving = null;
    this.v = null;
    this.wire();
  }

  get opts() { return this.state()?.memory_options || {}; }
  get isOpen() { return this.dlg.open; }

  // -- opening --------------------------------------------------------------
  open(bank, number) {
    const s = this.state() || {};
    const o = this.opts;
    const modes = o.modes || [];
    const vfoHz = s.frequency_hz || 0;
    const rx = this.inRange(vfoHz) ? vfoHz : null;
    this.v = {
      bank, number, step: 0, kind: "repeater", rx, mode: modes.includes("FM") ? "FM" : modes[0], filter: 1,
      dir: "dup-", offset: null, tx: null, shiftTouched: false,
      tone: "off", toneHz: 88.5, dtcs: "023", pol: "NN", name: "",
    };
    this.applyDefaultShift();
    $("mw-title").textContent = bank ? `New memory channel, ${bank} MHz band` : "New memory channel";
    $("mw-mode").replaceChildren(...modes.map((m) => new Option(m, m)));
    $("mw-filter").replaceChildren(...(o.filters || [1]).map((f) => new Option(`FIL${f}`, String(f))));
    $("mw-tonef").replaceChildren(...(o.tone_hz || []).map((t) => new Option(t.toFixed(1), String(t))));
    $("mw-pol").replaceChildren(...(o.dtcs_polarities || ["NN"]).map((p) => new Option(POLARITY_TEXT[p] || p, p)));
    document.querySelector('#memwiz [data-tone="dtcs"]').classList.toggle("hidden", !(o.tones || []).includes("dtcs"));
    $("mw-name").maxLength = s.memory_name_length || 16;
    this.buildChannels();
    this.fill();
    this.saving = null;
    this.setErr("");
    this.show();
    if (!this.dlg.open) this.dlg.showModal();
    $("mw-rx").focus();
  }

  buildChannels() {
    const empty = (this.channels() || []).filter((c) => c.empty).map((c) => c.number);
    if (!empty.includes(this.v.number)) this.v.number = empty[0] ?? null;
    $("mw-ch").replaceChildren(...empty.map((n) => new Option(`${n} (empty)`, String(n))));
    if (this.v.number != null) $("mw-ch").value = String(this.v.number);
  }

  // Copy the values into the fields (on open).
  fill() {
    const v = this.v;
    $("mw-rx").value = v.rx != null ? fmtMHz(v.rx) : "";
    $("mw-mode").value = v.mode || "";
    $("mw-filter").value = String(v.filter);
    $("mw-offset").value = v.offset != null ? fmtMHz(v.offset).replace(/\.?0+$/, "") : "";
    $("mw-tx").value = v.tx != null ? fmtMHz(v.tx) : "";
    $("mw-tonef").value = String(v.toneHz);
    $("mw-dtcs").value = v.dtcs;
    $("mw-pol").value = v.pol;
    $("mw-name").value = v.name;
  }

  // Read the fields back.
  read() {
    const v = this.v;
    v.number = Number($("mw-ch").value) || null;
    v.rx = parseMHz($("mw-rx").value);
    v.mode = $("mw-mode").value;
    v.filter = Number($("mw-filter").value) || 1;
    const off = parseMHz($("mw-offset").value);
    v.offset = off;
    v.tx = parseMHz($("mw-tx").value);
    v.toneHz = Number($("mw-tonef").value);
    v.dtcs = $("mw-dtcs").value.trim();
    v.pol = $("mw-pol").value;
    v.name = $("mw-name").value.replace(/\s+$/, "");
  }

  applyDefaultShift() {
    const v = this.v;
    if (v.shiftTouched || v.rx == null) return;
    const d = defaultShift(v.rx);
    if (!d) return;
    v.dir = d.dir;
    v.offset = d.offset;
  }

  // -- steps ------------------------------------------------------------------
  steps() {
    const v = this.v;
    return STEPS.filter((s) => (s !== "tx" || v.kind !== "simplex") && (s !== "tone" || v.mode === "FM"));
  }

  show() {
    const v = this.v;
    const steps = this.steps();
    v.step = Math.min(v.step, steps.length - 1);
    const here = steps[v.step];
    document.querySelectorAll("#memwiz fieldset[data-step]").forEach((f) => f.classList.toggle("hidden", f.dataset.step !== here));
    $("mw-step").textContent = `Step ${v.step + 1} of ${steps.length}`;
    $("mw-back").classList.toggle("hidden", v.step === 0);
    const last = v.step === steps.length - 1;
    $("mw-next").textContent = last ? "Save to radio" : "Next";
    pressOne("#memwiz [data-kind]", "kind", v.kind);
    pressOne("#memwiz [data-dir]", "dir", v.dir);
    pressOne("#memwiz [data-tone]", "tone", v.tone);
    $("mw-kind-hint").textContent = KIND_HINT[v.kind];
    $("mw-rpt").classList.toggle("hidden", v.kind !== "repeater");
    $("mw-split").classList.toggle("hidden", v.kind !== "split");
    $("mw-tone-hint").textContent = TONE_HINT[v.tone];
    $("mw-tonef-wrap").classList.toggle("hidden", v.tone !== "tone" && v.tone !== "tsql");
    $("mw-dtcs-wrap").classList.toggle("hidden", v.tone !== "dtcs");
    this.showTx();
    if (here === "name") this.summary();
    this.render();
  }

  txHz() {
    const v = this.v;
    if (v.rx == null) return null;
    if (v.kind === "repeater") return v.offset ? v.rx + (v.dir === "dup+" ? v.offset : -v.offset) : null;
    if (v.kind === "split") return v.tx;
    return v.rx;
  }

  showTx() {
    const v = this.v;
    const tx = this.txHz();
    const stores = this.opts.stores;
    let shown = "";
    let note = "";
    if (v.kind !== "simplex" && tx != null && v.rx != null && tx !== v.rx) {
      const d = tx - v.rx;
      shown = `Transmits on ${this.fmtHz(tx)} (${d > 0 ? "+" : MINUS}${fmtShift(d)})`;
      const model = this.state()?.model || "This radio";
      if (stores === "split" && v.kind === "repeater") note = `The ${model} stores a repeater shift as split, with this TX frequency.`;
      if (stores === "duplex" && v.kind === "split") note = `The ${model} stores a separate TX frequency as a repeater shift (DUP${d > 0 ? "+" : MINUS} ${fmtShift(d)}).`;
    }
    $("mw-txshow").textContent = shown;
    $("mw-store").textContent = note;
  }

  inRange(hz) {
    if (!hz) return false;
    const o = this.opts;
    const b = this.v?.bank ? o.banks?.[this.v.bank] : null;
    if (b) return hz >= b.low_hz && hz <= b.high_hz;
    return hz <= (o.max_hz || Infinity);
  }

  // The problem with this step's values, or "".
  check(step) {
    const v = this.v;
    const o = this.opts;
    const bank = v.bank ? o.banks?.[v.bank] : null;
    const where = bank ? ` the ${v.bank} MHz band (${fmtMHz(bank.low_hz)} to ${fmtMHz(bank.high_hz)})` : "";
    if (step === "what") {
      if (v.number == null) return "There is no empty channel left in this list.";
      if (v.rx == null) return "Enter the receive frequency in MHz, such as 146.94.";
      if (!this.inRange(v.rx)) return bank ? `The receive frequency must be in${where}.` : "That frequency is outside what this radio stores.";
      if (!v.mode) return "Pick a mode.";
    }
    if (step === "tx" && v.kind !== "simplex") {
      if (v.kind === "repeater" && !v.offset) return "Enter the offset in MHz, such as 0.6.";
      const tx = this.txHz();
      if (v.kind === "split" && tx == null) return "Enter the transmit frequency in MHz.";
      if (tx === v.rx) return "The transmit frequency is the receive frequency: pick Simplex for that.";
      if (!this.inRange(tx)) return bank ? `The transmit frequency must be in${where}.` : "The transmit frequency is outside what this radio stores.";
      if (o.stores === "duplex") {
        const shift = Math.abs(tx - v.rx);
        if (shift % 100) return "The radio stores the shift in steps of 100 Hz.";
        if (bank && shift > bank.max_offset_hz) return `The radio shifts TX by ${fmtShift(bank.max_offset_hz)} at most in this band.`;
      }
    }
    if (step === "tone" && v.mode === "FM") {
      if (v.tone === "dtcs" && !/^[0-7]{3}$/.test(v.dtcs)) return "A DTCS code is three digits 0 to 7, such as 023.";
    }
    if (step === "name") {
      const max = this.state()?.memory_name_length || 16;
      if (v.name.length > max) return `Names are at most ${max} characters.`;
      if (!/^[\x20-\x7e]*$/.test(v.name)) return "Names can use letters, digits, spaces and common symbols.";
    }
    return "";
  }

  summary() {
    const v = this.v;
    const tx = this.txHz();
    const rows = [["Channel", v.bank ? `${v.number} (${v.bank} MHz band)` : String(v.number)],
      ["Receive", `${this.fmtHz(v.rx)} ${v.mode} FIL${v.filter}`]];
    if (v.kind === "simplex" || tx == null || tx === v.rx) rows.push(["Transmit", "Same as receive"]);
    else rows.push(["Transmit", `${this.fmtHz(tx)} (${tx > v.rx ? "+" : MINUS}${fmtShift(tx - v.rx)})`]);
    if (v.mode === "FM") {
      const t = { off: "None", tone: `Tone ${v.toneHz.toFixed(1)} Hz`, tsql: `TSQL ${v.toneHz.toFixed(1)} Hz`,
        dtcs: `DTCS ${v.dtcs}${v.pol !== "NN" ? ` ${v.pol}` : ""}` }[v.tone];
      rows.push(["Tone", t]);
    }
    rows.push(["Name", v.name || "(none)"]);
    $("mw-summary").replaceChildren(...rows.flatMap(([k, val]) => {
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = val;
      return [dt, dd];
    }));
  }

  // Busy or not (state messages arrive while the wizard is open).
  render() {
    if (!this.v) return;
    const s = this.state() || {};
    const busy = !s.connected || !!(s.tx && s.tx.transmitting) || !!this.saving;
    $("mw-next").disabled = busy && this.v.step === this.steps().length - 1;
    $("mw-back").disabled = !!this.saving;
    if (this.saving) $("mw-next").textContent = "Saving...";
  }

  setErr(text) { $("mw-err").textContent = text || ""; }

  next() {
    this.read();
    const steps = this.steps();
    const here = steps[this.v.step];
    const problem = this.check(here);
    if (problem) { this.setErr(problem); return; }
    this.setErr("");
    if (this.v.step < steps.length - 1) {
      this.v.step += 1;
      this.show();
      const box = document.querySelector(`#memwiz fieldset[data-step="${steps[this.v.step]}"]`);
      const first = [...box.querySelectorAll("input, button[aria-pressed='true'], select")].find((e) => e.offsetParent !== null);
      if (first) first.focus();
      return;
    }
    for (const s of steps) {  // everything once more before writing
      const p = this.check(s);
      if (p) { this.setErr(p); return; }
    }
    this.save();
  }

  save() {
    const v = this.v;
    const fm = v.mode === "FM";
    const shift = v.kind === "repeater" ? v.dir : v.kind;
    this.saving = { bank: v.bank, number: v.number };
    this.send({
      type: "create_memory", bank: v.bank, channel: v.number, frequency_hz: v.rx, mode: v.mode, filter: v.filter,
      shift, offset_hz: v.kind === "repeater" ? v.offset : 0, tx_frequency_hz: v.kind === "split" ? v.tx : null,
      tone: fm ? v.tone : "off", tone_hz: fm && (v.tone === "tone" || v.tone === "tsql") ? v.toneHz : null,
      dtcs_code: fm && v.tone === "dtcs" ? v.dtcs : null, dtcs_polarity: v.pol, name: v.name,
    });
    this.render();
  }

  // -- replies ------------------------------------------------------------
  // memory_saved: true if it is the channel this wizard was writing.
  onSaved(ch) {
    if (this.isOpen && !this.saving) this.buildChannels();  // another page used one
    if (!this.saving || ch.number !== this.saving.number || ch.bank !== this.saving.bank) return false;
    this.saving = null;
    this.dlg.close();
    return true;
  }

  // An error while saving is this wizard's: shown here, so the user can fix and retry.
  onError(msg) {
    if (!this.saving || !["control_denied", "radio", "bad_request"].includes(msg.code)) return false;
    this.saving = null;
    this.setErr(msg.message);
    this.show();
    return true;
  }

  // -- events -------------------------------------------------------------
  wire() {
    $("mw-form").addEventListener("submit", (ev) => { ev.preventDefault(); if (!this.saving) this.next(); });
    $("mw-cancel").addEventListener("click", () => this.dlg.close());
    $("mw-back").addEventListener("click", () => {
      this.read();
      this.setErr("");
      this.v.step = Math.max(0, this.v.step - 1);
      this.show();
    });
    this.dlg.addEventListener("close", () => { this.saving = null; });
    document.querySelectorAll("#memwiz [data-kind]").forEach((b) => b.addEventListener("click", () => {
      this.read();
      this.v.kind = b.dataset.kind;
      if (this.v.kind === "split" && this.v.tx == null && this.v.rx != null) {
        this.v.tx = this.v.rx;
        $("mw-tx").value = fmtMHz(this.v.rx);
      }
      this.show();
    }));
    document.querySelectorAll("#memwiz [data-dir]").forEach((b) => b.addEventListener("click", () => {
      this.read();
      this.v.dir = b.dataset.dir;
      this.v.shiftTouched = true;
      this.show();
    }));
    document.querySelectorAll("#memwiz [data-tone]").forEach((b) => b.addEventListener("click", () => {
      this.read();
      this.v.tone = b.dataset.tone;
      this.show();
    }));
    // As the receive frequency is typed: the suggested shift follows it until
    // the user sets one. Only the offset field is rewritten, never the one
    // being typed in (redrawing during a click lost the click in WebKit).
    $("mw-rx").addEventListener("input", () => {
      this.read();
      const before = this.v.offset;
      this.applyDefaultShift();
      if (this.v.offset !== before) $("mw-offset").value = fmtMHz(this.v.offset).replace(/\.?0+$/, "");
      pressOne("#memwiz [data-dir]", "dir", this.v.dir);
    });
    $("mw-offset").addEventListener("input", () => { this.read(); this.v.shiftTouched = true; this.showTx(); });
    $("mw-tx").addEventListener("input", () => { this.read(); this.showTx(); });
    $("mw-mode").addEventListener("change", () => { this.read(); this.show(); });
    $("mw-name").addEventListener("input", () => { this.read(); this.summary(); });
  }
}
