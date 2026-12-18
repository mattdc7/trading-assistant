// Trading Assistant UI, Phase 1: one ticker, 1-min and 5-sec charts, HUD, entry/exit keys (SPEC §7, §8).
import {
  CandlestickSeries, ColorType, createChart, createTextWatermark, CrosshairMode, IChartApi, IPriceLine,
  ISeriesApi, LineSeries, LineStyle, UTCTimestamp,
} from "lightweight-charts";
import { Action, KeyRouter } from "./keys";

const WS_URL = "ws://127.0.0.1:8766";
// 10% .. 60% pullback lines: each a clearly different hue (none match VWAP, stops, targets or R lines)
const REV_COLORS = ["#90caf9", "#1e88e5", "#e040fb", "#00e5a0", "#ff6d00", "#bcaaa4"];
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
  drag: { name: string; price: number } | null = null;
  justDragged = 0;
  draggable: () => [string, number][] = () => [];
  onDragMove: (name: string, price: number) => void = () => {};
  onDragEnd: (name: string, price: number) => void = () => {};
  describe: (bar: Bar) => string = () => "";
  tip: HTMLDivElement;
  // drawing tools (right-click): horizontal line, trend line, measure
  tool: "hline" | "trend" | "measure" | null = null;
  anchor: { time: number; price: number } | null = null;
  measureEnd: { time: number; price: number } | null = null;
  measureBox: HTMLDivElement;
  menu: HTMLDivElement;
  drawings: { kind: "hline" | "trend"; line?: IPriceLine; series?: ISeriesApi<"Line"> }[] = [];
  onTool: (msg: string) => void = () => {};
  toolAt = 0;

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
      // keep session levels, the risk level and stops on screen (reversion tiers are left out: they'd squash the chart)
      autoscaleInfoProvider: (original: () => any) => {
        const res = original();
        if (!res) return res;
        let { minValue, maxValue } = res.priceRange;
        for (const [name, ln] of this.lines) {
          if (name.startsWith("rev")) continue;
          const p = ln.options().price;
          // a halt band far from price (e.g. 20% overnight) would flatten the candles: show it only when near
          if (name.startsWith("luld") && Math.abs(p - res.priceRange.maxValue) > 0.15 * res.priceRange.maxValue
              && Math.abs(p - res.priceRange.minValue) > 0.15 * res.priceRange.minValue) continue;
          if (p < minValue) minValue = p;
          if (p > maxValue) maxValue = p;
        }
        return { ...res, priceRange: { minValue, maxValue } };
      },
    });
    this.vwapOld = this.chart.addSeries(LineSeries, { color: "rgba(245,197,66,0.35)", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    this.vwapNow = this.chart.addSeries(LineSeries, { color: VWAP_COLOR, lineWidth: 2, priceLineVisible: false, lastValueVisible: true, title: "VWAP" });
    // Dragging a line: the pre-entry risk level (any direction) or a stop after entry (engine: tighten-only, or looser while still at/past break-even).
    el.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.ctrlKey || e.shiftKey) return;
      const y = e.clientY - el.getBoundingClientRect().top;
      for (const [name, price] of this.draggable()) {
        const c = this.candles.priceToCoordinate(price);
        if (c !== null && Math.abs(c - y) <= 7) {
          this.drag = { name, price };
          this.chart.applyOptions({ handleScroll: false, handleScale: false });
          el.style.cursor = "ns-resize";
          e.preventDefault();
          e.stopPropagation();
          return;
        }
      }
    }, true);
    window.addEventListener("mousemove", (e) => {
      const y = e.clientY - el.getBoundingClientRect().top;
      if (this.drag) {
        const p = this.candles.coordinateToPrice(y);
        if (p !== null) {
          this.drag.price = Math.round((p as number) * 100) / 100;
          const ln = this.lines.get(this.drag.name);
          ln?.applyOptions({ price: this.drag.price });
          this.onDragMove(this.drag.name, this.drag.price);
        }
        return;
      }
      if (e.target instanceof Node && el.contains(e.target)) {
        const near = this.draggable().some(([, price]) => {
          const c = this.candles.priceToCoordinate(price);
          return c !== null && Math.abs(c - y) <= 7;
        });
        el.style.cursor = near ? "ns-resize" : "";
      }
    });
    window.addEventListener("mouseup", () => {
      if (!this.drag) return;
      const d = this.drag;
      this.drag = null;
      this.justDragged = Date.now();
      this.chart.applyOptions({ handleScroll: true, handleScale: true });
      el.style.cursor = "";
      this.onDragEnd(d.name, d.price);
    });
    // Hover a candle: its high/low, and how far the stop sits beyond it.
    this.tip = document.createElement("div");
    this.tip.className = "candletip hidden";
    el.style.position = "relative";
    el.appendChild(this.tip);
    this.chart.subscribeCrosshairMove((param) => {
      const bar = param.time !== undefined && param.point ? (param.seriesData.get(this.candles) as Bar | undefined) : undefined;
      if (!bar || bar.high === undefined) { this.tip.classList.add("hidden"); return; }
      this.tip.innerHTML = this.describe(bar);
      this.tip.classList.remove("hidden");
    });
    // ---- drawing tools
    this.measureBox = document.createElement("div");
    this.measureBox.className = "measure hidden";
    el.appendChild(this.measureBox);
    this.menu = document.createElement("div");
    this.menu.className = "ctxmenu hidden";
    this.menu.innerHTML = `<button data-t="hline">Horizontal line</button><button data-t="trend">Trend line</button>
      <button data-t="measure">Measure (peak to trough)</button><button data-t="clear">Delete drawings</button>`;
    el.appendChild(this.menu);
    el.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      this.menu.style.left = `${Math.min(e.clientX - r.left, r.width - 190)}px`;
      this.menu.style.top = `${Math.min(e.clientY - r.top, r.height - 130)}px`;
      this.menu.classList.remove("hidden");
    });
    this.menu.addEventListener("mousedown", (e) => e.stopPropagation());
    this.menu.querySelectorAll<HTMLButtonElement>("button").forEach((b) => (b.onclick = (e) => {
      e.stopPropagation();
      this.menu.classList.add("hidden");
      const t = b.dataset.t!;
      if (t === "clear") return this.clearDrawings();
      this.setTool(t as any);
    }));
    window.addEventListener("mousedown", (e) => { if (!this.menu.contains(e.target as Node)) this.menu.classList.add("hidden"); });
    // Drawing clicks use the page's own click events: the chart library merges two quick clicks into a double-click.
    el.addEventListener("click", (e) => {
      if (!this.tool || this.menu.contains(e.target as Node)) return;
      const r = el.getBoundingClientRect();
      this.toolAt = Date.now();
      this.toolClick(e.clientX - r.left, e.clientY - r.top);
      e.stopPropagation();
    }, true);
    this.chart.timeScale().subscribeVisibleLogicalRangeChange(() => this.drawMeasure());
    this.chart.subscribeCrosshairMove((param) => {
      if (this.tool === "measure" && this.anchor && param.point && !this.measureEnd) {
        const price = this.candles.coordinateToPrice(param.point.y);
        const time = this.chart.timeScale().coordinateToTime(param.point.x);
        if (price !== null && time !== null) this.drawMeasure({ time: time as number, price: price as number });
      }
    });
    this.chart.subscribeClick((param) => {
      const ev = param.sourceEvent;
      if (!ev || !param.point) return;
      if (Date.now() - this.justDragged < 300) return;      // the click that ends a drag
      if (this.tool || Date.now() - this.toolAt < 400) return;   // drawing clicks are handled below
      const price = this.candles.coordinateToPrice(param.point.y) ?? undefined;
      const bar = param.time !== undefined ? (param.seriesData.get(this.candles) as Bar | undefined) : undefined;
      onClick({ price: price === null ? undefined : (price as number), bar, ctrl: ev.ctrlKey, shift: ev.shiftKey });
    });
  }

  setTool(t: "hline" | "trend" | "measure" | null) {
    this.tool = t;
    this.anchor = null;
    if (t === "measure" || t === null) { this.measureEnd = null; this.measureBox.classList.add("hidden"); }
    this.onTool(t === "hline" ? "Click the chart to place a horizontal line (Esc cancels)"
      : t === "trend" ? "Click the start, then the end of the trend line (Esc cancels)"
      : t === "measure" ? "Click a peak, then a trough (or the other way) to measure (Esc cancels)" : "");
  }

  toolClick(x: number, y: number) {
    const price = this.candles.coordinateToPrice(y) as number | null;
    const time = this.chart.timeScale().coordinateToTime(x) as number | null;
    if (price === null) return;
    const p = Math.round(price * 100) / 100;
    if (this.tool === "hline") {
      const line = this.candles.createPriceLine({ price: p, color: "#e6edf3", lineWidth: 1, lineStyle: LineStyle.Solid, axisLabelVisible: true, title: "line" });
      this.drawings.push({ kind: "hline", line });
      this.tool = null;
      return;
    }
    if (time === null) return this.onTool("Click on the candles, not past the last bar");
    if (!this.anchor) {
      this.anchor = { time, price: p };
      if (this.tool === "measure") this.measureEnd = null;
      return;
    }
    if (this.tool === "trend") {
      if (time === this.anchor.time) return;
      const pts = [this.anchor, { time, price: p }].sort((a, b) => a.time - b.time);
      const series = this.chart.addSeries(LineSeries, { color: "#e6edf3", lineWidth: 1, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: () => null });
      series.setData(pts.map((q) => ({ time: q.time as UTCTimestamp, value: q.price })));
      this.drawings.push({ kind: "trend", series });
      this.tool = null; this.anchor = null;
      return;
    }
    if (this.tool === "measure") {
      this.measureEnd = { time, price: p };
      this.drawMeasure();
      this.tool = null;                                   // the box stays until the next measure or Esc
    }
  }

  drawMeasure(live?: { time: number; price: number }) {
    const a = this.anchor, b = live ?? this.measureEnd;
    if (!a || !b) return;
    const ts = this.chart.timeScale();
    const x1 = ts.timeToCoordinate(a.time as UTCTimestamp), x2 = ts.timeToCoordinate(b.time as UTCTimestamp);
    const y1 = this.candles.priceToCoordinate(a.price), y2 = this.candles.priceToCoordinate(b.price);
    if (x1 === null || x2 === null || y1 === null || y2 === null) { this.measureBox.classList.add("hidden"); return; }
    const d = b.price - a.price, pct = (d / a.price) * 100;
    const secs = Math.abs(b.time - a.time);
    const dur = secs >= 3600 ? `${Math.floor(secs / 3600)}h ${Math.round((secs % 3600) / 60)}m` : secs >= 60 ? `${Math.round(secs / 60)} min` : `${secs}s`;
    const bars = Math.round(secs / (this.tf === "5s" ? 5 : 60));
    const m = this.measureBox;
    m.className = `measure ${d >= 0 ? "up" : "down"}`;
    m.style.left = `${Math.min(x1, x2)}px`; m.style.top = `${Math.min(y1, y2)}px`;
    m.style.width = `${Math.max(2, Math.abs(x2 - x1))}px`; m.style.height = `${Math.max(2, Math.abs(y2 - y1))}px`;
    m.innerHTML = `<span>${d >= 0 ? "+" : ""}${d.toFixed(2)} (${pct >= 0 ? "+" : ""}${pct.toFixed(1)}%) · ${bars} bars · ${dur}</span>`;
  }

  clearDrawings() {
    for (const d of this.drawings) {
      if (d.line) this.candles.removePriceLine(d.line);
      if (d.series) this.chart.removeSeries(d.series);
    }
    this.drawings = [];
    this.setTool(null);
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
    if (this.drag && this.drag.name === name) return;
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
  updateAvailable = false;
  flipMode = false;          // choosing the risk level for a flip
  showPnl = false;           // today's P&L is hidden until clicked

  constructor() {
    this.connect();
    window.addEventListener("keydown", (e) => {
      if ((e.target as HTMLElement)?.tagName === "INPUT") return;
      if (e.key === "Escape" && this.views.some((v) => v.tool || v.measureEnd)) {
        for (const v of this.views) v.setTool(null);
        e.preventDefault();
        return;
      }
      if (this.flipMode && !e.repeat && (e.key === "Enter" || e.key === "Escape")) {
        e.preventDefault();
        if (e.key === "Enter") this.confirmFlip(); else this.cancelFlip();
        return;
      }
      const a = this.keys.keyDown(e);
      if (a || e.code.startsWith("F") || e.ctrlKey) e.preventDefault();
      if (a) this.act(a);
    });
    window.addEventListener("keyup", (e) => this.keys.keyUp(e));
    window.addEventListener("blur", () => this.keys.keyUp({ code: "KeyA" }));
    this.buildHelp();
    this.buildButtons();
    document.getElementById("hud")!.addEventListener("click", (e) => {
      if ((e.target as HTMLElement).closest("#daypnl")) { this.showPnl = !this.showPnl; if (this.snap) this.renderHud(this.snap); }
    });
    const box = document.getElementById("tickerbox") as HTMLInputElement;
    box.addEventListener("keydown", (e) => {
      e.stopPropagation();
      if (e.key === "Enter") { this.focus(box.value.trim().toUpperCase()); box.classList.add("hidden"); }
      if (e.key === "Escape") box.classList.add("hidden");
    });
    box.addEventListener("blur", () => box.classList.add("hidden"));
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
      case "auto_exit": return this.send("auto_exit");
      case "stop": return this.send("stop", { which: a.which });
      case "target": return this.send("target", { r: a.r });
      case "target_size": return this.send("target_size");
      case "escape": return this.send("escape");
      case "panic": return this.send("panic", { all: a.all });
      case "help": return document.getElementById("help")!.classList.toggle("hidden");
      case "focus": return; // Phase 1 has one panel
      case "ticker_box": return this.openTickerBox();
      case "arm_trigger": return this.toast("conditional entries: Phase 3", "info");
      case "tranche": return this.toast("tranches: Phase 2", "info");
    }
  }

  onMessage(m: any) {
    if (m.type === "init") {
      if (this.views.length && m.symbol !== this.symbol) {
        for (const v of this.views) v.chart.remove();
        this.views = [];
      }
      this.symbol = m.symbol;
      if (!this.views.length) {
        const click = (p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) => this.onChartClick(p);
        this.views = [
          new ChartView(document.getElementById("chart1m")!, "1m", m.symbol, click),
          new ChartView(document.getElementById("chart5s")!, "5s", m.symbol, click),
        ];
        for (const v of this.views) {
          v.draggable = () => this.draggableLines();
          v.describe = (bar) => this.describeCandle(bar);
          v.onTool = (msg) => { if (msg) this.toast(msg, "info"); };
          v.onDragMove = (name, price) => { for (const o of this.views) if (o !== v) o.lines.get(name)?.applyOptions({ price }); };
          v.onDragEnd = (name, price) => {
            if (name === "level") this.send("level", { price });
            else if (name.startsWith("ord:")) this.send("stop", { price });
          };
        }
      }
      this.views[0].setBars(m.bars["1m"]);
      this.views[1].setBars(m.bars["5s"]);
      for (const v of this.views) v.setVwap(m.bars.vwap);
      this.render(m.snapshot);
    } else if (m.type === "update") {
      if (m.symbol !== this.symbol) return;
      this.views[0]?.updateBar(m.bar1m);
      this.views[1]?.updateBar(m.bar5s);
      const t = m.bar5s?.time;
      if (t) for (const v of this.views) v.updateVwap(t, m.vwap);
      this.render(m.snapshot);
      this.renderAlerts(m.alerts);
      this.renderMovers(m.movers || []);
      this.updateAvailable = !!m.update_available;
    } else if (m.type === "result") {
      if (!m.ok) this.toast(`${m.cmd}: ${m.error}`, "warn");
      else if (m.info) this.toast(m.info, "info");
      else if (m.cmd === "enter") this.toast(`entry sent: ${m.shares} shares ${m.warnings?.join(", ") ?? ""}`, "info");
      else if (m.cmd === "target_size") this.toast(`target size ${fmtSize(m.size)}`, "info");
    }
  }

  focus(sym: string) {
    if (sym && sym !== this.symbol) this.send("focus", { symbol: sym });
  }

  openTickerBox() {
    const box = document.getElementById("tickerbox") as HTMLInputElement;
    box.classList.remove("hidden");
    box.value = "";
    box.focus();
  }

  draggableLines(): [string, number][] {
    const s = this.snap;
    if (!s) return [];
    if (this.flipMode && s.trader_level != null) return [["level", s.trader_level]];
    if (!s.position) {
      const lvl = s.trader_level ?? this.autoLevel();
      return lvl != null ? [["level", lvl]] : [];
    }
    return s.orders.filter((o: any) => o.role === "stop" && o.stop != null).map((o: any) => [`ord:${o.id}`, o.stop]);
  }

  autoLevel(): number | null {
    const pv = this.snap?.previews;
    if (pv?.short?.auto) return pv.short.level;
    if (pv?.long?.auto) return pv.long.level;
    return null;
  }

  onChartClick(p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) {
    const last = this.snap?.market?.last;
    if (!p.ctrl && !p.shift && p.price !== undefined && (this.flipMode || !this.snap?.position)) {
      // plain click before entry: risk level at the clicked price (drag it to adjust)
      this.send("level", { price: Math.round(p.price * 100) / 100 });
      return;
    }
    if (p.ctrl && p.bar && last != null) {
      // that candle's high if above price, low if below (SPEC §8)
      const lvl = p.bar.high > last ? p.bar.high : p.bar.low;
      if (this.snap?.position && !this.flipMode) this.send("stop", { price: lvl, cushion: true });
      else this.send("level", { price: lvl, cushion: true });
    } else if (p.shift && p.price !== undefined && this.snap?.position) {
      this.send("target", { price: Math.round(p.price * 100) / 100 });
    }
  }

  render(s: Snapshot) {
    this.snap = s;
    if (this.flipMode && !s.position && !s.flip_pending) this.flipMode = false;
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
        v.line("level", this.flipMode || s.flip_pending ? s.trader_level : null, "#b388ff", "flip risk level", LineStyle.Solid, 2);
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
    const d2 = (x: any) => (x == null ? "—" : Number(x).toFixed(2));
    const lockBanner = s.halted ? `${m.symbol} TRADING HALTED: ${s.halted}`
      : !s.ready ? "Not reconciled with broker: entries blocked"
      : r.daily_locked ? "DAILY LOCKOUT: live trading locked for the day"
      : r.ticker_locked ? `${m.symbol} locked for the day` : s.guard_block ? `Position guard: ${s.guard_block}` : "";
    this.banner(lockBanner, lockBanner ? "critical" : "");
    document.getElementById("update")!.classList.toggle("hidden", !this.updateAvailable);
    const dayNet = r.day_net == null ? null : Number(r.day_net);
    const pnl = this.showPnl
      ? `<span id="daypnl" class="daypnl ${dayNet != null && dayNet < 0 ? "down" : "up"}" title="Click to hide">Day ${dayNet == null ? "—" : `${dayNet >= 0 ? "+" : "−"}$${Math.abs(dayNet).toFixed(2)}`}${r.virtual_balance ? ` · acct $${Number(r.virtual_balance).toFixed(2)}` : ""}</span>`
      : `<span id="daypnl" class="daypnl hiddenval" title="Click to show today's P&L">Day P&L ••••</span>`;
    const spread = m.bid != null && m.ask != null ? m.ask - m.bid : null;
    const ls = s.limit_state;
    document.getElementById("hud")!.innerHTML = `
      <div class="hudtop"><b class="sym">${m.symbol}</b><span class="muted">${m.session ?? ""}</span>
        <span class="pctup ${m.pct_up == null ? "" : m.pct_up >= 0 ? "up" : "down"}" title="vs previous close">${m.pct_up == null ? "prev close ?" : `${m.pct_up >= 0 ? "+" : ""}${(m.pct_up * 100).toFixed(1)}%`}</span>${pnl}</div>
      ${s.halted ? `<div class="haltnow">HALTED: ${s.halted}</div>` : ls ? `<div class="haltnow">LIMIT ${ls.side.toUpperCase()} ${ls.secs}s: a 5-minute pause follows at 15s</div>` : ""}
      ${this.sharesBox(s)}
      <div class="quote"><span>Last <b>${f2(m.last)}</b></span><span>Bid <b>${f2(m.bid)}</b></span><span>Ask <b>${f2(m.ask)}</b></span><span>Spread <b>${f2(spread)}</b></span></div>
      <div class="row">${s.halt ? `Halt band <b class="band">${f2(s.halt.lower)} – ${f2(s.halt.upper)}</b> (${s.halt.label})` : "No halt band this session"}${s.tight_band ? ' <span class="tight">closed &gt; $3: tight band</span>' : ""}</div>
      <div class="row muted">PM ${f2(m.pm_high)}/${f2(m.pm_low)} · HOD/LOD ${f2(m.hod)}/${f2(m.lod)} · AH ${f2(m.ah_high)}/${f2(m.ah_low)} · VWAP ${f2(m.vwap)}</div>
      ${p ? `<div class="row">Stop <b>${f2(p.stop)}</b> · R/sh ${f2(p.r)} · open R ${p.open_r == null ? "—" : p.open_r.toFixed(2)} · unreal $${f2(p.unrealized)} · real $${f2(p.realized)}</div>
        <div class="row">${p.no_auto_target ? '<b class="warn">Auto exit OFF</b> (Shift+V turns it on)' : `Target ${f2(p.target)} (${fmtSize(p.target_size)})`}${p.exit_all ? " · <b>EXITING</b>" : ""} · costs $${f2(p.costs)}</div>`
      : `<div class="row">Risk level ${f2(s.trader_level)} · target size ${fmtSize(s.target_size)}</div>`}
      <div class="row muted">Risk $${d2(r.limits?.normal_risk)}/$${d2(r.limits?.big_risk)} big · kill $${d2(r.limits?.kill)} · loss: ticker ${d2(r.ticker_loss)}/${d2(r.limits?.ticker_max_loss)} · day ${d2(r.daily_loss)}/${d2(r.limits?.daily_max_loss)}</div>`;
    this.renderTrades(s.trades || []);
    const go = document.getElementById("flipgo"), no = document.getElementById("flipno");
    if (go) go.onclick = () => this.confirmFlip();
    if (no) no.onclick = () => this.cancelFlip();
  }

  startFlip() {
    const p = this.snap?.position;
    if (!p) return this.toast("no position to flip", "warn");
    if (this.snap?.flip_pending) return this.toast("flip already in progress", "warn");
    this.flipMode = true;
    this.send("level", { price: null });
    const to = p.side === "long" ? "short" : "long";
    this.toast(`Flip to ${to}: click the chart ${to === "short" ? "above" : "below"} price for the new risk level, then Enter`, "info");
  }

  confirmFlip() {
    const lvl = this.snap?.trader_level;
    if (lvl == null) return this.toast("flip: set the new risk level first (click the chart)", "warn");
    this.flipMode = false;
    this.send("flip", { price: lvl });
  }

  cancelFlip() {
    this.flipMode = false;
    this.send("level", { price: null });
    this.toast("flip cancelled", "info");
  }

  /** Hover readout: candle H/L/O/C and the stop's distance beyond it. */
  describeCandle(b: Bar): string {
    const s = this.snap;
    const f = (x: number) => x.toFixed(2);
    let html = `<div><b>H ${f(b.high)}</b> · <b>L ${f(b.low)}</b> <span class="muted">O ${f(b.open)} C ${f(b.close)}</span></div>`;
    if (!s) return html;
    let side: string | null = null, stop: number | null = null, label = "stop", rps: number | null = null;
    const pos = s.position, m = s.market;
    if (pos && !this.flipMode) {
      side = pos.side; stop = pos.stop; rps = pos.r;
    } else {
      const lvl = s.trader_level ?? this.autoLevel();
      if (lvl != null) {
        side = lvl < (m.ask ?? m.last) ? "long" : "short";
        stop = lvl; label = this.flipMode ? "flip level" : "risk level";
        const ref = side === "long" ? m.ask : m.bid;
        if (ref != null) rps = Math.abs(ref - lvl);
      }
    }
    if (side == null || stop == null) return html;
    const edge = side === "long" ? b.low : b.high;
    const dist = side === "long" ? edge - stop : stop - edge;      // > 0: stop is beyond the candle
    const where = side === "long" ? (dist >= 0 ? "below the low" : "ABOVE the low") : (dist >= 0 ? "above the high" : "BELOW the high");
    const r = rps ? ` = ${(Math.abs(dist) / rps).toFixed(2)} R` : "";
    html += `<div class="${dist >= 0 ? "" : "inside"}">${label} ${f(stop)} is ${f(Math.abs(dist))} ${where}${r}</div>`;
    return html;
  }

  sharesBox(s: Snapshot): string {
    const m = s.market, pv = s.previews || {};
    if (s.flip_pending) return `<div class="sharesbox flip"><div class="lbl">Flip</div><div class="n">closing…</div><div class="why">the new entry is sent once the close fills</div></div>`;
    if (this.flipMode && s.position) {
      const to = s.position.side === "long" ? "short" : "long";
      const x = s.trader_level != null ? pv[to] : null;
      const btns = `<div class="flipbtns"><button id="flipgo"${x && !x.rejected ? "" : " disabled"}>Confirm flip (Enter)</button><button id="flipno">Cancel (Esc)</button></div>`;
      if (!x) return `<div class="sharesbox flip"><div class="lbl">Flip to ${to}</div><div class="why">Click the chart ${to === "short" ? "above" : "below"} price to set the new risk level</div>${btns}</div>`;
      if (x.rejected) return `<div class="sharesbox flip blocked"><div class="lbl">Flip to ${to}</div><div class="n">0</div><div class="why">${x.rejected}</div>${btns}</div>`;
      return `<div class="sharesbox flip"><div class="lbl">Flip to ${to}: close ${s.position.held}, then</div><div class="n">${x.shares}</div>
        <div class="why">stop ${x.level.toFixed(2)} · risk $${x.risk.toFixed(2)} · re-sized when sent${x.warnings.length ? " · " + x.warnings.join(", ") : ""}</div>${btns}</div>`;
    }
    const side = s.position ? s.position.side
      : s.trader_level != null ? (s.trader_level < (m.ask ?? m.last) ? "long" : "short")
      : pv.short?.auto ? "short" : pv.long?.auto ? "long" : null;
    if (!side) return `<div class="sharesbox muted">Click the chart to set a risk level</div>`;
    const x = pv[side];
    if (s.position) {
      const pos = s.position;
      const add = !x ? "" : x.rejected ? `can add 0 · ${x.rejected}` : `can add ${x.shares} at stop ${x.level.toFixed(2)}`;
      return `<div class="sharesbox ${side}"><div class="lbl">In trade (${side}) · bought ${pos.entry_filled ?? pos.held}</div><div class="n">${pos.held} sh <small>@ ${pos.avg.toFixed(2)}</small></div>
        <div class="why muted">${add}</div></div>`;
    }
    if (!x) return "";
    const what = `Shares allowed (${side})`;
    const halt = x.warnings ? x.warnings.find((w: string) => w.startsWith("HALT RISK")) : null;
    if (x.rejected) return `<div class="sharesbox blocked"><div class="lbl">${what}</div><div class="n">0</div><div class="why">${x.rejected}</div></div>`;
    return `<div class="sharesbox ${side}"><div class="lbl">${what}</div><div class="n">${x.shares}</div>
      <div class="why">stop ${x.level.toFixed(2)} · cap ${x.cap.toFixed(2)} · risk $${x.risk.toFixed(2)}${x.warnings.length ? " · " + x.warnings.filter((w: string) => w !== halt).join(", ") : ""}</div>
      ${halt ? `<div class="haltwarn">⚠ ${halt}</div>` : ""}</div>`;
  }

  renderMovers(rows: any[]) {
    const el = document.getElementById("movers")!;
    const pct = (x: number | null) => (x == null ? "—" : `${(x * 100).toFixed(0)}%`);
    el.innerHTML = `<table><tr><th>Ticker</th><th>Last</th><th>Up</th><th>Max</th><th>Halt band</th><th>Last signal</th></tr>${
      rows.slice(0, 6).map((r) => `<tr class="mrow ${r.mover ? "" : "muted"} ${r.symbol === this.symbol ? "sel" : ""}" data-sym="${r.symbol}"><td>${r.symbol}${r.traded ? " ●" : ""}${r.tight_band ? ' <span class="tight" title="Closed above $3 yesterday: tight 10% halt band">10%</span>' : ""}</td>
        <td>${r.last?.toFixed(2) ?? "—"}</td><td>${pct(r.pct)}</td><td>${pct(r.max_pct)}</td>
        <td>${r.band ? `${r.band[0].toFixed(2)}–${r.band[1].toFixed(2)} (${r.band[2]})` : "none now"}</td>
        <td>${r.last_signal.replace(/_/g, " ")}</td></tr>`).join("")}</table>`;
    el.querySelectorAll<HTMLElement>(".mrow").forEach((tr) => (tr.onclick = () => this.focus(tr.dataset.sym!)));
  }

  renderTrades(trades: any[]) {
    const el = document.getElementById("trades")!;
    const n = (x: any) => (x == null ? "—" : Number(x).toFixed(2));
    el.innerHTML = trades.length ? trades.slice().reverse().map((t) => {
      const net = Number(t.net ?? t.realized);
      return `<div class="trade"><b>${t.symbol}</b> ${t.side} ${t.shares} · in ${n(t.avg)} → out ${n(t.exit_avg)} · <span class="${net >= 0 ? "up" : "down"}">${net >= 0 ? "+" : ""}${net.toFixed(2)}</span> <span class="muted">(costs ${n(t.costs)})</span></div>`;
    }).join("") : `<div class="muted">No closed trades yet</div>`;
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
    const el = document.getElementById("help")!;
    el.innerHTML = keyboardMap();
    el.querySelectorAll<HTMLButtonElement>("button.kbtn").forEach((b) => {
      b.onclick = () => { b.blur(); this.act(KEY_ACTIONS[Number(b.dataset.ka)]); };
    });
  }

  buildButtons() {
    const btns: [string, Action][] = [
      ["Long", { kind: "enter", side: "long", big: false }], ["Big long", { kind: "enter", side: "long", big: true }],
      ["Short", { kind: "enter", side: "short", big: false }], ["Big short", { kind: "enter", side: "short", big: true }],
      ["Stop BE", { kind: "stop", which: "BE" }], ["Stop 1R", { kind: "stop", which: "1R" }],
      ["Slide", { kind: "stop", which: "slide" }], ["Sell ½", { kind: "exit_partial", fraction: 0.5 }],
      ["Sell ¼", { kind: "exit_partial", fraction: 0.25 }], ["Close", { kind: "exit_full" }],
      ["Target 5R", { kind: "target", r: 5 as any }], ["Target size", { kind: "target_size" }],
      ["Esc", { kind: "escape" }], ["PANIC", { kind: "panic", all: false }],
    ];
    const el = document.getElementById("buttons")!;
    const flip = document.createElement("button");
    flip.textContent = "Flip";
    flip.className = "flipbtn";
    flip.title = "Close this position and enter the other side. Asks for the new risk level first.";
    flip.onclick = () => { flip.blur(); this.startFlip(); };   // blur: Enter must confirm, not click Flip again
    el.appendChild(flip);
    for (const [label, a] of btns) {
      const b = document.createElement("button");
      b.textContent = label;
      if (a.kind === "panic") b.className = "danger";
      b.onclick = () => {
        b.blur();     // so Enter/Space later can't press this button again
        this.act(a);  // trader's rule 2026-12-16: no on-screen confirmation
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

// On-screen keyboard: every hotkey drawn on its real key (US layout), coloured by kind.
// Each action on a key is also a button: clicking it does what the hotkey does (no confirmation).
type KeyDef = { kind: string; acts: [string, string, Action][] };   // [button label, hotkey hint, action]
const lvl = (k: "Q" | "W" | "E" | "Z" | "X" | "C" | "EN" | "CN"): Action => ({ kind: "level_key", key: k });
const KEYS: Record<string, KeyDef> = {
  Esc: { kind: "cancel", acts: [["Cancel", "Esc", { kind: "escape" }]] },
  F12: { kind: "nav", acts: [["Hide", "F12", { kind: "help" }]] },
  "`": { kind: "nav", acts: [["Ticker", "`", { kind: "ticker_box" }]] },
  "1": { kind: "stop", acts: [["Stop 1R", "1", { kind: "stop", which: "1R" }], ["Tgt 1R", "^1", { kind: "target", r: 1 }]] },
  "2": { kind: "stop", acts: [["Stop 2R", "2", { kind: "stop", which: "2R" }], ["Tgt 2R", "^2", { kind: "target", r: 2 }]] },
  "3": { kind: "stop", acts: [["Stop 3R", "3", { kind: "stop", which: "3R" }], ["Tgt 3R", "^3", { kind: "target", r: 3 }]] },
  Q: { kind: "level", acts: [["Risk HOD", "Q", lvl("Q")]] },
  W: { kind: "level", acts: [["Risk PMH", "W", lvl("W")]] },
  E: { kind: "level", acts: [["Risk 1m H", "E", lvl("E")], ["Risk now H", "⇧E", lvl("EN")]] },
  R: { kind: "exit", acts: [["Sell ½", "R", { kind: "exit_partial", fraction: 0.5 }], ["Sell ¼", "⇧R", { kind: "exit_partial", fraction: 0.25 }], ["Close", "A+R", { kind: "exit_full" }]] },
  T: { kind: "none", acts: [] },
  A: { kind: "mod", acts: [] },
  S: { kind: "entry", acts: [["Short", "A+S", { kind: "enter", side: "short", big: false }], ["Big short", "⇧S", { kind: "enter", side: "short", big: true }]] },
  D: { kind: "none", acts: [] },
  F: { kind: "entry", acts: [["Long", "A+F", { kind: "enter", side: "long", big: false }], ["Big long", "⇧F", { kind: "enter", side: "long", big: true }]] },
  G: { kind: "stop", acts: [["Slide stop", "G", { kind: "stop", which: "slide" }]] },
  Z: { kind: "level", acts: [["Risk LOD", "Z", lvl("Z")]] },
  X: { kind: "level", acts: [["Risk PML", "X", lvl("X")], ["PANIC", "^X", { kind: "panic", all: false }]] },
  C: { kind: "level", acts: [["Risk 1m L", "C", lvl("C")], ["Risk now L", "⇧C", lvl("CN")]] },
  V: { kind: "stop", acts: [["Tgt size", "V", { kind: "target_size" }], ["No 5R exit", "⇧V", { kind: "auto_exit" }]] },
  B: { kind: "stop", acts: [["Stop BE", "B", { kind: "stop", which: "BE" }]] },
};
const ROWS: string[][] = [
  ["Esc", "F12", "`", "1", "2", "3"],
  ["Tab", "Q", "W", "E", "R", "T"],
  ["Caps", "A", "S", "D", "F", "G"],
  ["Shift", "Z", "X", "C", "V", "B"],
];
const KEY_ACTIONS: Action[] = [];
function keyboardMap(): string {
  KEY_ACTIONS.length = 0;
  const rows = ROWS.map((r, i) => `<div class="kbrow" style="margin-left:${[0, 6, 12, 18][i]}px">${r.map((k) => {
    if (["Tab", "Caps", "Shift"].includes(k)) return `<div class="key mod wide"><b>${k}</b></div>`;
    const d = KEYS[k] ?? { kind: "none", acts: [] };
    const btns = d.acts.map(([label, hint, a]) => {
      KEY_ACTIONS.push(a);
      const danger = a.kind === "panic" ? " danger" : "";
      return `<button class="kbtn${danger}" data-ka="${KEY_ACTIONS.length - 1}" title="${label} (${hint})">${label}${/[⇧^]|A\+/.test(hint) && !["EN", "CN"].includes((a as any).key) && a.kind !== "auto_exit" ? `<i>${hint.replace(/[A-Z0-9]$/, "")}</i>` : ""}</button>`;
    }).join("");
    const note = k === "A" ? `<span>hold + S/F/R</span>` : "";
    return `<div class="key ${d.kind}"><b>${k}</b>${btns}${note}</div>`;
  }).join("")}</div>`).join("");
  return `<div class="kbhead"><b>Hotkeys</b> <span class="muted">click or press · ⇧ Shift · ^ Ctrl · A+ hold A · right-click chart to draw/measure</span></div>${rows}`;
}

function fmtSize(x: number) {
  return x >= 1 ? "100%" : x === 0.5 ? "1/2" : x === 0.25 ? "1/4" : String(x);
}

(window as any).taApp = new App();
