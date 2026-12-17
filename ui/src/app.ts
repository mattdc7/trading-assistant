// Trading Assistant UI, Phase 1: one ticker, 1-min and 5-sec charts, HUD, entry/exit keys (SPEC §7, §8).
import {
  CandlestickSeries, ColorType, createChart, createTextWatermark, CrosshairMode, IChartApi, IPriceLine,
  ISeriesApi, LineSeries, LineStyle, UTCTimestamp,
} from "lightweight-charts";
import { Action, HOTKEY_HELP, KeyRouter } from "./keys";

const WS_URL = "ws://127.0.0.1:8766";
const REV_COLORS = ["#7fb3ff", "#5ea0ff", "#a58bff", "#d27dff", "#ff7dc8", "#ff8a7a"]; // none match VWAP
const VWAP_COLOR = "#f5c542";

type Bar = { time: number; open: number; high: number; low: number; close: number };
type Snapshot = any; // shape defined by engine.snapshot() in engine/app.py

// ---------------------------------------------------------------- time: show Eastern Time on the axis
const etFmt = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit",
});
function etOffset(t: number): number {
  const p = Object.fromEntries(etFmt.formatToParts(new Date(t * 1000)).map((x) => [x.type, x.value]));
  const asUtc = Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour % 24, +p.minute, +p.second) / 1000;
  return asUtc - t;
}
const ct = (t: number) => (t + etOffset(t)) as UTCTimestamp;

// ---------------------------------------------------------------- chart panel
class ChartView {
  chart: IChartApi;
  candles: ISeriesApi<"Candlestick">;
  vwapNow: ISeriesApi<"Line">;
  vwapOld: ISeriesApi<"Line">;
  lines = new Map<string, IPriceLine>();
  data: Bar[] = [];

  constructor(el: HTMLElement, public tf: "5s" | "1m", symbol: string, onClick: (p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) => void) {
    this.chart = createChart(el, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: "#101418" }, textColor: "#c9d1d9", attributionLogo: true },
      grid: { vertLines: { color: "#1b2229" }, horzLines: { color: "#1b2229" } },
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: { timeVisible: true, secondsVisible: tf === "5s", rightOffset: 8 },
    });
    createTextWatermark(this.chart.panes()[0], {
      horzAlign: "center", vertAlign: "center",
      lines: [{ text: symbol, color: "rgba(140,150,160,0.07)", fontSize: 72 }, { text: tf, color: "rgba(140,150,160,0.12)", fontSize: 20 }],
    });
    this.candles = this.chart.addSeries(CandlestickSeries, {
      upColor: "#26a69a", downColor: "#ef5350", borderVisible: false, wickUpColor: "#26a69a", wickDownColor: "#ef5350",
    });
    this.vwapOld = this.chart.addSeries(LineSeries, { color: "rgba(245,197,66,0.35)", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    this.vwapNow = this.chart.addSeries(LineSeries, { color: VWAP_COLOR, lineWidth: 2, priceLineVisible: false, lastValueVisible: false, title: "VWAP" });
    this.chart.subscribeClick((param) => {
      const ev = param.sourceEvent;
      if (!ev || !param.point) return;
      const price = this.candles.coordinateToPrice(param.point.y) ?? undefined;
      const bar = param.time !== undefined ? (param.seriesData.get(this.candles) as Bar | undefined) : undefined;
      onClick({ price: price === null ? undefined : (price as number), bar, ctrl: ev.ctrlKey, shift: ev.shiftKey });
    });
  }

  setBars(bars: Bar[]) {
    this.data = bars.map((b) => ({ ...b, time: ct(b.time) }));
    this.candles.setData(this.data as any);
  }

  updateBar(b: Bar | null) {
    if (!b) return;
    const bar = { ...b, time: ct(b.time) };
    const last = this.data[this.data.length - 1];
    if (last && bar.time < last.time) return;
    if (last && bar.time === last.time) this.data[this.data.length - 1] = bar;
    else this.data.push(bar);
    this.candles.update(bar as any);
  }

  setVwap(segments: { time: number; value: number }[][]) {
    const bucket = this.tf === "5s" ? 5 : 60;
    const norm = (seg: { time: number; value: number }[]) => {
      const m = new Map<number, number>();
      for (const p of seg) m.set(p.time - (p.time % bucket), p.value);
      return [...m.entries()].map(([t, v]) => ({ time: ct(t), value: v }));
    };
    const old: any[] = [];
    segments.slice(0, -1).forEach((s) => { old.push(...norm(s)); if (s.length) old.push({ time: ct(s[s.length - 1].time - (s[s.length - 1].time % bucket) + bucket) }); });
    const uniq = new Map<number, any>();
    for (const p of old) uniq.set(p.time as number, p);
    this.vwapOld.setData([...uniq.values()].sort((a, b) => a.time - b.time));
    this.vwapNow.setData(segments.length ? norm(segments[segments.length - 1]) : []);
  }

  updateVwap(t: number, v: number | null) {
    if (v === null) return;
    const bucket = this.tf === "5s" ? 5 : 60;
    try { this.vwapNow.update({ time: ct(t - (t % bucket)), value: v }); } catch { /* new segment: next init redraws */ }
  }

  /** Keep a named horizontal line in sync; null removes it. */
  line(name: string, price: number | null | undefined, color: string, title: string, style = LineStyle.Solid, width: 1 | 2 | 3 = 1) {
    const cur = this.lines.get(name);
    if (price === null || price === undefined || !isFinite(price)) {
      if (cur) { this.candles.removePriceLine(cur); this.lines.delete(name); }
      return;
    }
    if (cur) cur.applyOptions({ price, color, title, lineStyle: style, lineWidth: width });
    else this.lines.set(name, this.candles.createPriceLine({ price, color, title, lineStyle: style, lineWidth: width, axisLabelVisible: true }));
  }

  clearLines(prefix: string, keep: Set<string>) {
    for (const k of [...this.lines.keys()]) if (k.startsWith(prefix) && !keep.has(k)) this.line(k, null, "", "");
  }
}

// ---------------------------------------------------------------- app
class App {
  ws!: WebSocket;
  symbol = "";
  views: ChartView[] = [];
  snap: Snapshot = null;
  keys = new KeyRouter(150);
  msgId = 0;

  constructor() {
    this.connect();
    window.addEventListener("keydown", (e) => {
      if ((e.target as HTMLElement)?.tagName === "INPUT") return;
      const a = this.keys.keyDown(e);
      if (a || e.code.startsWith("F") || e.ctrlKey) e.preventDefault();
      if (a) this.act(a);
    });
    window.addEventListener("keyup", (e) => this.keys.keyUp(e));
    window.addEventListener("blur", () => this.keys.keyUp({ code: "KeyA" }));
    this.buildHelp();
    this.buildButtons();
  }

  connect() {
    this.ws = new WebSocket(WS_URL);
    this.ws.onmessage = (ev) => this.onMessage(JSON.parse(ev.data));
    this.ws.onclose = () => { this.banner("Engine disconnected: retrying…", "critical"); setTimeout(() => this.connect(), 1500); };
    this.ws.onopen = () => this.banner("", "");
  }

  send(cmd: string, extra: Record<string, unknown> = {}) {
    if (this.ws.readyState !== WebSocket.OPEN) return this.toast("engine not connected", "critical");
    this.ws.send(JSON.stringify({ cmd, symbol: this.symbol, id: ++this.msgId, ...extra }));
  }

  act(a: Action) {
    switch (a.kind) {
      case "enter": return this.send("enter", { side: a.side, big: a.big });
      case "exit_full": return this.send("exit_full");
      case "exit_partial": return this.send("exit_partial", { fraction: a.fraction });
      case "level_key": return this.send("level_key", { key: a.key });
      case "stop": return this.send("stop", { which: a.which });
      case "target": return this.send("target", { r: a.r });
      case "target_size": return this.send("target_size");
      case "escape": return this.send("escape");
      case "panic": return this.send("panic", { all: a.all });
      case "help": return document.getElementById("help")!.classList.toggle("hidden");
      case "focus": return; // Phase 1 has one panel
      case "ticker_box": return this.toast("ticker box: Phase 2 (one ticker in Phase 1)", "info");
      case "arm_trigger": return this.toast("conditional entries: Phase 3", "info");
      case "tranche": return this.toast("tranches: Phase 2", "info");
    }
  }

  onMessage(m: any) {
    if (m.type === "init") {
      this.symbol = m.symbol;
      if (!this.views.length) {
        const click = (p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) => this.onChartClick(p);
        this.views = [
          new ChartView(document.getElementById("chart1m")!, "1m", m.symbol, click),
          new ChartView(document.getElementById("chart5s")!, "5s", m.symbol, click),
        ];
      }
      this.views[0].setBars(m.bars["1m"]);
      this.views[1].setBars(m.bars["5s"]);
      for (const v of this.views) v.setVwap(m.bars.vwap);
      this.render(m.snapshot);
    } else if (m.type === "update") {
      this.views[0]?.updateBar(m.bar1m);
      this.views[1]?.updateBar(m.bar5s);
      const t = m.bar5s?.time;
      if (t) for (const v of this.views) v.updateVwap(t, m.vwap);
      this.render(m.snapshot);
      this.renderAlerts(m.alerts);
      this.renderMovers(m.movers || []);
    } else if (m.type === "result") {
      if (!m.ok) this.toast(`${m.cmd}: ${m.error}`, "warn");
      else if (m.info) this.toast(m.info, "info");
      else if (m.cmd === "enter") this.toast(`entry sent: ${m.shares} shares ${m.warnings?.join(", ") ?? ""}`, "info");
      else if (m.cmd === "target_size") this.toast(`target size ${fmtSize(m.size)}`, "info");
    }
  }

  onChartClick(p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) {
    const last = this.snap?.market?.last;
    if (p.ctrl && p.bar && last != null) {
      // that candle's high if above price, low if below (SPEC §8)
      const lvl = p.bar.high > last ? p.bar.high : p.bar.low;
      if (this.snap?.position) this.send("stop", { price: lvl });
      else this.send("level", { price: lvl });
    } else if (p.shift && p.price !== undefined && this.snap?.position) {
      this.send("target", { price: Math.round(p.price * 100) / 100 });
    }
  }

  render(s: Snapshot) {
    this.snap = s;
    const m = s.market;
    for (const v of this.views) {
      v.line("hod", m.hod, "#e0e0e0", "HOD", LineStyle.Dashed);
      v.line("lod", m.lod, "#e0e0e0", "LOD", LineStyle.Dashed);
      v.line("pmh", m.pm_high, "#8bc34a", "PM high", LineStyle.Dotted);
      v.line("pml", m.pm_low, "#8bc34a", "PM low", LineStyle.Dotted);
      v.line("ahh", m.ah_high, "#ffb74d", "AH high", LineStyle.Dotted);
      v.line("ahl", m.ah_low, "#ffb74d", "AH low", LineStyle.Dotted);
      v.line("luld_up", s.halt?.upper, "#ff1744", `halt ${s.halt?.label ?? ""}`, LineStyle.Dashed, 2);
      v.line("luld_dn", s.halt?.lower, "#ff1744", `halt ${s.halt?.label ?? ""}`, LineStyle.Dashed, 2);
      (m.reversion || []).forEach(([pct, price]: [number, number], i: number) =>
        v.line(`rev${i}`, price, REV_COLORS[i % REV_COLORS.length], `-${Math.round(pct * 100)}%`, LineStyle.SparseDotted));
      const pos = s.position;
      const keep = new Set<string>();
      if (pos) {
        v.line("avg", pos.avg, "#9e9e9e", `avg ${pos.side}`, LineStyle.Solid);
        for (const [k, price] of Object.entries(pos.r_lines || {})) { v.line(`R:${k}`, price as number, "#4fc3f7", k, LineStyle.LargeDashed); keep.add(`R:${k}`); }
        v.line("target", pos.target, "#66bb6a", `target ${fmtSize(pos.target_size)}`, LineStyle.Solid, 2);
        for (const o of s.orders) {
          if (o.role === "entry") continue;
          const name = `ord:${o.id}`;
          keep.add(name);
          v.line(name, o.stop ?? o.limit, o.role === "stop" ? "#ef5350" : "#ff9800", `${o.role} ${o.qty}${o.busy ? " …" : ""}`, LineStyle.Solid, 2);
        }
        v.line("level", null, "", "");
        v.clearLines("pre:", new Set());
      } else {
        v.line("avg", null, "", ""); v.line("target", null, "", "");
        const lvl = s.trader_level;
        v.line("level", lvl, "#ff5252", "risk level", LineStyle.Solid, 2);
        const side = lvl == null ? null : lvl < (m.ask ?? m.last) ? "long" : "short";
        const pv = side ? s.previews?.[side] : (s.previews?.short?.auto ? s.previews.short : s.previews?.long?.auto ? s.previews.long : null);
        const pk = new Set<string>();
        if (pv && !pv.rejected) {
          for (const [k, price] of Object.entries(pv.r_lines)) { v.line(`pre:${k}`, price as number, "#4fc3f7", `${k} (${pv.shares} sh)`, LineStyle.Dotted); pk.add(`pre:${k}`); }
          if (pv.auto) v.line("level", pv.level, "#ff5252", "auto risk level", LineStyle.Solid, 2);
        }
        v.clearLines("pre:", pk);
      }
      v.clearLines("R:", keep);
      v.clearLines("ord:", keep);
    }
    this.renderHud(s);
  }

  renderHud(s: Snapshot) {
    const m = s.market, r = s.risk, p = s.position;
    const f2 = (x: number | null | undefined) => (x == null ? "—" : x.toFixed(2));
    const pct = (x: number | null | undefined) => (x == null ? "—" : `${(x * 100).toFixed(1)}%`);
    const lockBanner = !s.ready ? "Not reconciled with broker: entries blocked"
      : r.daily_locked ? "DAILY LOCKOUT: live trading locked for the day"
      : r.ticker_locked ? `${m.symbol} locked for the day` : s.guard_block ? `Position guard: ${s.guard_block}` : "";
    this.banner(lockBanner, lockBanner ? "critical" : "");
    const pv = s.previews;
    const pvRow = (side: string) => {
      const x = pv?.[side];
      if (!x) return "";
      return x.rejected ? `<div class="muted">${side}: ${x.rejected}</div>`
        : `<div>${side}: <b>${x.shares}</b> sh, stop ${f2(x.level)}${x.auto ? " (auto)" : ""}, cap ${f2(x.cap)}, risk $${f2(x.risk)}${x.warnings.length ? " · " + x.warnings.join(", ") : ""}</div>`;
    };
    document.getElementById("hud")!.innerHTML = `
      <h2>${m.symbol} <span class="muted">${m.session ?? ""}</span></h2>
      <div class="big">${f2(m.last)} <span class="muted">${f2(m.bid)} × ${f2(m.ask)}</span></div>
      <div>${s.halt ? `Halt band ${f2(s.halt.lower)} – ${f2(s.halt.upper)} (${s.halt.label})` : "No halt band this session"}${s.tight_band ? ' · <span class="tight">closed above $3: tight band</span>' : ""}</div>
      <div>Up on day ${pct(m.pct_up)} · down from high ${pct(m.pct_down_from_high)} · VWAP ${f2(m.vwap)}</div>
      <hr>
      ${p ? `
        <div class="pos ${p.side}">${p.side.toUpperCase()} ${p.held} @ ${f2(p.avg)}</div>
        <div>Stop ${f2(p.stop)} · risk level ${f2(p.risk_level)} · R/share ${f2(p.r)}</div>
        <div>Open R ${p.open_r == null ? "—" : p.open_r.toFixed(2)} · unrealized $${f2(p.unrealized)} · realized $${f2(p.realized)}</div>
        <div>Target ${f2(p.target)} (${fmtSize(p.target_size)})${p.exit_all ? " · <b>EXITING</b>" : ""}</div>
        ${pv?.[p.side] ? (pv[p.side].rejected ? `<div class="muted">Add: ${pv[p.side].rejected}</div>`
          : `<div>Add: up to <b>${pv[p.side].shares}</b> sh at stop ${f2(pv[p.side].level)}, cap ${f2(pv[p.side].cap)}</div>`) : ""}
        <div class="muted">${s.orders.map((o: any) => `${o.origin} ${o.qty} @ ${f2(o.stop ?? o.limit)} [${o.status}${o.busy ? ", pending" : ""}]`).join("<br>")}</div>`
      : `<div>Risk level ${f2(s.trader_level)} · target size ${fmtSize(s.target_size)}</div>${pvRow("long")}${pvRow("short")}`}
      <hr>
      <div>Sizing balance $${r.sizing_balance} · normal $${r.limits?.normal_risk} · big $${r.limits?.big_risk} · kill $${r.limits?.kill}</div>
      <div>Ticker loss $${r.ticker_loss} used / $${r.ticker_remaining} left</div>
      <div>Daily loss $${r.daily_loss} used / $${r.daily_remaining} left</div>`;
  }

  renderMovers(rows: any[]) {
    const el = document.getElementById("movers")!;
    const pct = (x: number | null) => (x == null ? "—" : `${(x * 100).toFixed(0)}%`);
    el.innerHTML = `<table><tr><th>Ticker</th><th>Last</th><th>Up</th><th>Max</th><th>Halt band</th><th>Last signal</th></tr>${
      rows.map((r) => `<tr class="${r.mover ? "" : "muted"}"><td>${r.symbol}${r.traded ? " ●" : ""}${r.tight_band ? ' <span class="tight" title="Closed above $3 yesterday: tight 10% halt band">10%</span>' : ""}</td>
        <td>${r.last?.toFixed(2) ?? "—"}</td><td>${pct(r.pct)}</td><td>${pct(r.max_pct)}</td>
        <td>${r.band ? `${r.band[0].toFixed(2)}–${r.band[1].toFixed(2)} (${r.band[2]})` : "none now"}</td>
        <td>${r.last_signal.replace(/_/g, " ")}</td></tr>`).join("")}</table>`;
  }

  renderAlerts(alerts: any[]) {
    const el = document.getElementById("alerts")!;
    el.innerHTML = alerts.slice().reverse().map((a) =>
      `<div class="alert ${a.level}">${new Date(a.ts * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour12: false })} ${a.symbol ?? ""} ${a.text}</div>`).join("");
  }

  banner(text: string, level: string) {
    const b = document.getElementById("banner")!;
    b.textContent = text;
    b.className = text ? `banner ${level}` : "banner hidden";
  }

  toast(text: string, level: string) {
    const t = document.createElement("div");
    t.className = `toast ${level}`;
    t.textContent = text;
    document.getElementById("toasts")!.appendChild(t);
    setTimeout(() => t.remove(), 3500);
  }

  buildHelp() {
    document.getElementById("help")!.innerHTML =
      `<h3>Hotkeys (F12)</h3><table>${HOTKEY_HELP.map(([k, d]) => `<tr><td><kbd>${k}</kbd></td><td>${d}</td></tr>`).join("")}</table>`;
  }

  buildButtons() {
    const btns: [string, Action][] = [
      ["Long", { kind: "enter", side: "long", big: false }], ["Big long", { kind: "enter", side: "long", big: true }],
      ["Short", { kind: "enter", side: "short", big: false }], ["Big short", { kind: "enter", side: "short", big: true }],
      ["Stop BE", { kind: "stop", which: "BE" }], ["Stop 1R", { kind: "stop", which: "1R" }],
      ["Slide", { kind: "stop", which: "slide" }], ["Sell ½", { kind: "exit_partial", fraction: 0.5 }],
      ["Sell ¼", { kind: "exit_partial", fraction: 0.25 }], ["Close", { kind: "exit_full" }],
      ["Target 2R", { kind: "target", r: 2 }], ["Target size", { kind: "target_size" }],
      ["Esc", { kind: "escape" }], ["PANIC", { kind: "panic", all: false }],
    ];
    const el = document.getElementById("buttons")!;
    for (const [label, a] of btns) {
      const b = document.createElement("button");
      b.textContent = label;
      if (a.kind === "panic") b.className = "danger";
      b.onclick = () => {
        // on-screen entries still take two steps: click, then confirm (SPEC §1, risk-increasing = two keys)
        if (a.kind === "enter" && !confirm(`${label}: send entry?`)) return;
        this.act(a);
      };
      el.appendChild(b);
    }
    const ack = document.createElement("button");
    ack.textContent = "Seen guard alert: unblock entries";
    ack.title = "Acknowledge the Position Guard alert. Entries unblock only if the broker and the app now agree.";
    ack.onclick = () => this.send("guard_ack");
    el.appendChild(ack);
  }
}

function fmtSize(x: number) {
  return x >= 1 ? "100%" : x === 0.5 ? "1/2" : x === 0.25 ? "1/4" : String(x);
}

new App();
