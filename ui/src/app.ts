// Trading Assistant UI, Phase 1: one ticker, 1-min and 5-sec charts, HUD, entry/exit keys (SPEC §7, §8).
import {
  CandlestickSeries, ColorType, createChart, createTextWatermark, CrosshairMode, HistogramSeries, IChartApi, IPriceLine,
  ISeriesApi, LineSeries, LineStyle, UTCTimestamp,
} from "lightweight-charts";
import { Action, KeyRouter } from "./keys";

const WS_URL = "ws://127.0.0.1:8766";
// 10% .. 60% pullback lines: each a clearly different hue (none match VWAP, stops, targets or R lines)
const REV_COLORS = ["#90caf9", "#1e88e5", "#e040fb", "#00e5a0", "#ff6d00", "#bcaaa4"];
const VWAP_COLOR = "#f5c542";

type Bar = { time: number; open: number; high: number; low: number; close: number; volume?: number };
/** Footprint cells of one bar: [price, bought at the ask, sold at the bid, between]. */
type FpRow = [number, number, number, number];
/** A circle on the chart for an entry or exit (epoch seconds). */
// Longs: circles. Shorts: triangles pointing up for buys, down for sells. Entries hollow, exits solid.
type Marker = { t: number; price: number; label: string; color: string; entry: boolean; short: boolean; buy: boolean };
const TRADE_COLORS = ["#ffd54f", "#4fc3f7", "#f06292", "#aed581", "#ba68c8", "#ff8a65", "#4db6ac", "#e0e0e0"];
const tradeColor = (n: number) => TRADE_COLORS[(n - 1) % TRADE_COLORS.length];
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
type TF = "5s" | "1m" | "5m" | "15m" | "1d";
const TF_SEC: Record<TF, number> = { "5s": 5, "1m": 60, "5m": 300, "15m": 900, "1d": 86400 };
const TF_LABEL: Record<TF, string> = { "5s": "5 sec", "1m": "1 min", "5m": "5 min", "15m": "15 min", "1d": "Daily" };
const TFS: TF[] = ["5s", "1m", "5m", "15m", "1d"];
/** A drawing shared by every chart of the ticker. Times are chart (ET) seconds. */
type Drawing = { id: number; kind: "hline"; price: number } | { id: number; kind: "trend"; t1: number; p1: number; t2: number; p2: number; ext?: boolean };
type Measure = { t1: number; p1: number; t2: number; p2: number };
type DragState =
  | { kind: "line"; name: string; price: number }
  | { kind: "hline"; id: number }
  | { kind: "trend-end"; id: number; end: 1 | 2 }
  | { kind: "trend-move"; id: number; x0: number; y0: number; orig: { x1: number; y1: number; x2: number; y2: number } }
  | { kind: "measure-corner"; corner: "bl" | "tr" };

class ChartView {
  chart: IChartApi;
  candles: ISeriesApi<"Candlestick">;
  vwapNow: ISeriesApi<"Line">;
  vwapOld: ISeriesApi<"Line">;
  lines = new Map<string, IPriceLine>();
  data: Bar[] = [];
  drag: DragState | null = null;
  justDragged = 0;
  draggable: () => [string, number][] = () => [];
  onDragMove: (name: string, price: number) => void = () => {};
  onDragEnd: (name: string, price: number) => void = () => {};
  describe: (bar: Bar) => string = () => "";
  tip: HTMLDivElement;
  // drawings (owned by the App, shared by all timeframes) and this chart's measure box
  getDrawings: () => Drawing[] = () => [];
  onDrawingsChanged: () => void = () => {};
  addDrawing: (d: Drawing) => void = () => {};
  removeDrawing: (id: number) => void = () => {};
  onCrosshair: (time: number | null, price: number | null) => void = () => {};
  drawn = new Map<number, { line?: IPriceLine }>();
  svg: SVGSVGElement;
  hover: number | null = null;
  svgHtml = "";
  tool: "hline" | "trend" | "measure" | null = null;
  anchor: { time: number; price: number } | null = null;
  measure: Measure | null = null;
  measureBox: HTMLDivElement;
  xhair: HTMLDivElement;
  menu: HTMLDivElement;
  menuTarget: number | null = null;
  onTool: (msg: string) => void = () => {};
  toolAt = 0;
  syncing = false;
  vline!: HTMLDivElement;
  sec: number;
  ep: number[] = [];                 // each bar's start in epoch seconds (data[] holds chart/ET times)
  under: HTMLCanvasElement;          // behind the candles: session shading, volume profile
  over: HTMLCanvasElement;           // in front: footprint numbers, trade circles
  fpOn = false;
  profileOn = true;
  markers: Marker[] = [];
  patterns: any[] = [];              // recent pattern signals for this ticker (engine/patterns.py)
  fpSigs: any[] = [];                // footprint entry signals (engine/fpsignals.py)
  fpHits: { x: number; y: number; s: any }[] = [];
  targetR: () => number | null = () => null;
  patOn = true;
  spikeMult = 3;
  dCache = new Map<number, number>();                     // $ volume box: this many times the 20-bar average
  getFp: (t: number) => FpRow[] | undefined = () => undefined;
  getFlow5: (t: number) => [number, number] | undefined = () => undefined;
  volAll!: ISeriesApi<"Histogram">;
  volBuy!: ISeriesApi<"Histogram">;
  ovAt = 0;
  ovDirty = true;
  dead = false;

  constructor(public el: HTMLElement, public tf: TF, symbol: string, onClick: (p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) => void) {
    this.sec = TF_SEC[tf];
    this.chart = createChart(el, {
      autoSize: true,
      // transparent: the session shading and volume profile are drawn on a canvas behind the candles
      layout: { background: { type: ColorType.Solid, color: "rgba(0,0,0,0)" }, textColor: "#c9d1d9", attributionLogo: true },
      grid: { vertLines: { color: "#1b2229" }, horzLines: { color: "#1b2229" } },
      // the library's vertical line snaps to bar centres; ours (.vline) follows the mouse exactly
      crosshair: { mode: CrosshairMode.Normal, vertLine: { visible: false, labelVisible: true } },
      timeScale: { timeVisible: tf !== "1d", secondsVisible: tf === "5s", rightOffset: 8 },
    });
    createTextWatermark(this.chart.panes()[0], {
      horzAlign: "center", vertAlign: "center",
      lines: [{ text: symbol, color: "rgba(140,150,160,0.07)", fontSize: 72 }, { text: TF_LABEL[tf], color: "rgba(140,150,160,0.12)", fontSize: 20 }],
    });
    this.candles = this.chart.addSeries(CandlestickSeries, {
      upColor: "#26a69a", downColor: "#ef5350", borderVisible: false, wickUpColor: "#26a69a", wickDownColor: "#ef5350",
      // keep session levels, the risk level and stops on screen (pullback tiers and far halt bands are left out)
      autoscaleInfoProvider: (original: () => any) => {
        const res = original();
        if (!res || this.tf === "1d" || this.fpOn) return res;      // footprint: candles only, so the cells are readable
        let { minValue, maxValue } = res.priceRange;
        // Only the candles and the session levels (PM/HOD/LOD/AH) size the chart, so it doesn't jump when
        // the R lines, risk level or target move; those lines just move over a steady scale. Levels far from
        // the candles are left off so the candles keep at least about half the height.
        const lo0 = minValue, hi0 = maxValue, reach = Math.max(hi0 - lo0, hi0 * 0.01) * 0.6;
        const take = (p: number) => {
          if (p < minValue && p >= lo0 - reach) minValue = p;
          if (p > maxValue && p <= hi0 + reach) maxValue = p;
        };
        for (const name of ["hod", "lod", "pmh", "pml", "ahh", "ahl"]) {
          const ln = this.lines.get(name);
          if (ln) take(ln.options().price);
        }
        // % lines from the session high: the next one below the candles, if it is near
        const revs = [...this.lines.entries()].filter(([k]) => k.startsWith("rev")).map(([, l]) => l.options().price).sort((a, b) => b - a);
        const below = revs.find((p) => p < lo0);
        if (below !== undefined) take(below);
        return { ...res, priceRange: { minValue, maxValue } };
      },
    });
    // volume under the candles: the whole bar red (sold) with the bought part green on top of it; gray = no buy/sell split
    this.volAll = this.chart.addSeries(HistogramSeries, { priceScaleId: "vol", priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false });
    this.volBuy = this.chart.addSeries(HistogramSeries, { priceScaleId: "vol", priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false, color: "rgba(38,166,154,0.75)" });
    this.chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
    this.candles.priceScale().applyOptions({ scaleMargins: { top: 0.04, bottom: 0.18 } });
    this.vwapOld = this.chart.addSeries(LineSeries, { color: "rgba(245,197,66,0.35)", lineWidth: 1, priceLineVisible: false, lastValueVisible: false });
    this.vwapNow = this.chart.addSeries(LineSeries, { color: VWAP_COLOR, lineWidth: 2, priceLineVisible: false, lastValueVisible: tf !== "1d", title: "VWAP" });

    // ---- hover readout (top right) and drawing overlays
    this.tip = document.createElement("div");
    this.tip.className = "candletip hidden";
    el.style.position = "relative";
    el.appendChild(this.tip);
    this.measureBox = document.createElement("div");
    this.measureBox.className = "measure hidden";
    el.appendChild(this.measureBox);
    // trend lines are drawn on an SVG overlay at fractional bar positions, so they follow the mouse and can run past the last bar
    this.svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    this.svg.setAttribute("class", "trends");
    el.appendChild(this.svg);
    this.under = document.createElement("canvas");
    this.under.className = "under";
    el.insertBefore(this.under, el.firstChild);
    this.chart.chartElement().style.position = "relative";
    this.chart.chartElement().style.zIndex = "1";
    this.over = document.createElement("canvas");
    this.over.className = "over";
    el.appendChild(this.over);
    const frame = () => {
      if (this.dead) return;
      this.drawTrends();
      if (this.measure) this.drawMeasure();
      const now = performance.now();
      if (this.ovDirty || now - this.ovAt > 250) { this.ovAt = now; this.ovDirty = false; try { this.drawOverlays(); } catch { /* chart not ready */ } }
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
    this.menu = document.createElement("div");
    this.menu.className = "ctxmenu hidden";
    el.appendChild(this.menu);
    this.xhair = document.createElement("div");
    this.xhair.className = "xhair hidden";
    el.appendChild(this.xhair);
    this.vline = document.createElement("div");
    this.vline.className = "vline hidden";
    el.appendChild(this.vline);
    el.addEventListener("mouseleave", () => { this.vline.classList.add("hidden"); this.onCrosshair(null, null); });

    // ---- pointer: drag drawings, measure corners and the app's lines (risk level, stops, target)
    el.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.ctrlKey || e.shiftKey || this.tool) return;
      const r = el.getBoundingClientRect();
      const hit = this.hitTest(e.clientX - r.left, e.clientY - r.top);
      if (!hit) return;
      this.drag = hit;
      this.chart.applyOptions({ handleScroll: false, handleScale: false });
      e.preventDefault();
      e.stopPropagation();
    }, true);
    window.addEventListener("mousemove", (e) => {
      const r = el.getBoundingClientRect();
      const x = e.clientX - r.left, y = e.clientY - r.top;
      if (this.drag) return this.dragTo(x, y);
      if (e.target instanceof Node && el.contains(e.target) && !this.tool) {
        const h = this.hitTest(x, y);
        this.hover = h && (h.kind === "trend-move" || h.kind === "trend-end") ? h.id : null;
        el.style.cursor = !h ? "" : h.kind === "line" || h.kind === "hline" ? "ns-resize" : h.kind === "trend-move" ? "move" : "nwse-resize";
      }
    });
    window.addEventListener("mouseup", () => {
      if (!this.drag) return;
      const d = this.drag;
      this.drag = null;
      this.justDragged = Date.now();
      this.chart.applyOptions({ handleScroll: true, handleScale: true });
      el.style.cursor = "";
      if (d.kind === "line") this.onDragEnd(d.name, d.price);
      else if (d.kind !== "measure-corner") {
        const dr = this.getDrawings().find((g) => g.id === d.id);
        const r2 = (v: number) => Math.round(v * 100) / 100;
        if (dr?.kind === "trend") { dr.p1 = r2(dr.p1); dr.p2 = r2(dr.p2); }
        if (dr?.kind === "hline") dr.price = r2(dr.price);
        this.onDrawingsChanged();
      }
    });

    // ---- right-click menu
    el.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      const h = this.hitTest(e.clientX - r.left, e.clientY - r.top);
      this.menuTarget = h && (h.kind === "hline" || h.kind === "trend-move" || h.kind === "trend-end") ? h.id : null;
      const tgt = this.getDrawings().find((g) => g.id === this.menuTarget);
      this.menu.innerHTML = (this.menuTarget !== null ? `<button data-t="delete">Delete this line</button>` : "") +
        (tgt?.kind === "trend" ? `<button data-t="ext">${tgt.ext ? "Stop extending right" : "Extend line to the right"}</button>` : "") +
        `<button data-t="hline">Horizontal line</button><button data-t="trend">Trend line</button>
         <button data-t="measure">Measure (peak to trough)</button><button data-t="clear">Delete all drawings</button>`;
      this.menu.querySelectorAll<HTMLButtonElement>("button").forEach((b) => (b.onclick = (ev) => {
        ev.stopPropagation();
        this.menu.classList.add("hidden");
        const t = b.dataset.t!;
        if (t === "delete" && this.menuTarget !== null) return this.removeDrawing(this.menuTarget);
        if (t === "ext") { if (tgt?.kind === "trend") tgt.ext = !tgt.ext; return this.onDrawingsChanged(); }
        if (t === "clear") { for (const d of [...this.getDrawings()]) this.removeDrawing(d.id); this.measure = null; this.drawMeasure(); return; }
        this.setTool(t as any);
      }));
      this.menu.style.left = `${Math.min(e.clientX - r.left, r.width - 190)}px`;
      this.menu.style.top = `${Math.min(e.clientY - r.top, r.height - 150)}px`;
      this.menu.classList.remove("hidden");
    });
    this.menu.addEventListener("mousedown", (e) => e.stopPropagation());
    window.addEventListener("mousedown", (e) => { if (!this.menu.contains(e.target as Node)) this.menu.classList.add("hidden"); });
    // Drawing clicks use the page's own click events: the chart library merges two quick clicks into a double-click.
    el.addEventListener("click", (e) => {
      if (!this.tool || this.menu.contains(e.target as Node)) return;
      const r = el.getBoundingClientRect();
      this.toolAt = Date.now();
      this.toolClick(e.clientX - r.left, e.clientY - r.top);
      e.stopPropagation();
    }, true);

    this.chart.timeScale().subscribeVisibleLogicalRangeChange(() => { this.drawMeasure(); this.ovDirty = true; });
    this.chart.subscribeCrosshairMove((param) => {
      const bar = param.time !== undefined && param.point ? (param.seriesData.get(this.candles) as Bar | undefined) : undefined;
      if (!bar || bar.high === undefined) this.tip.classList.add("hidden");
      else {
        const fp = param.point ? this.fpText(param.point.x, param.point.y) : "";
        this.tip.innerHTML = fp + this.describe(bar) + this.volText(bar.time as number); this.tip.classList.remove("hidden");
      }
      if (this.tool === "measure" && this.anchor && param.point) {
        const price = this.candles.coordinateToPrice(param.point.y);
        const time = this.chart.timeScale().coordinateToTime(param.point.x);
        if (price !== null && time !== null) {
          this.measure = { t1: this.anchor.time, p1: this.anchor.price, t2: time as number, p2: price as number };
          this.drawMeasure();
        }
      }
      // Only real mouse moves are shared. A crosshair set by another chart (no sourceEvent) used to echo back
      // and pull the hovered chart's line to the other chart's bar time: the jumpy vertical line.
      if (this.syncing || !param.sourceEvent) return;
      this.xhair.classList.add("hidden");                    // the mouse is on this chart
      if (!param.point) { this.vline.classList.add("hidden"); return this.onCrosshair(null, null); }
      this.vline.style.left = `${param.point.x}px`;
      this.vline.classList.toggle("hidden", param.point.x > this.chart.timeScale().width());
      const price = this.candles.coordinateToPrice(param.point.y) as number | null;
      const time = this.xt(param.point.x) ?? (param.time as number | undefined) ?? null;
      this.onCrosshair(time, price);
    });
    this.chart.subscribeClick((param) => {
      const ev = param.sourceEvent;
      if (!ev || !param.point) return;
      if (Date.now() - this.justDragged < 300) return;      // the click that ends a drag
      if (this.tool || Date.now() - this.toolAt < 400) return;   // drawing clicks are handled above
      const price = this.candles.coordinateToPrice(param.point.y) ?? undefined;
      const bar = param.time !== undefined ? (param.seriesData.get(this.candles) as Bar | undefined) : undefined;
      onClick({ price: price === null ? undefined : (price as number), bar, ctrl: ev.ctrlKey, shift: ev.shiftKey });
    });
  }

  snap(t: number): number { return t - (((t % this.sec) + this.sec) % this.sec); }

  destroy() { this.dead = true; this.chart.remove(); }

  /** Bought and sold volume of bar i where trade-by-trade data exists. */
  split(i: number): [number, number] | undefined {
    if (this.tf === "5s") return this.getFlow5(this.ep[i]);
    const fp = this.fpFor(i);
    if (!fp) return undefined;
    let b = 0, s = 0;
    for (const r of fp) { b += r[1] + r[3] / 2; s += r[2] + r[3] / 2; }
    return [b, s];
  }

  volPoint(i: number): [any, any] {
    const bar = this.data[i], total = bar.volume ?? 0, sp = this.split(i);
    if (!sp || sp[0] + sp[1] <= 0) return [{ time: bar.time, value: total, color: "rgba(139,148,158,0.45)" }, { time: bar.time }];
    const buy = total * (sp[0] / (sp[0] + sp[1]));
    return [{ time: bar.time, value: total, color: "rgba(239,83,80,0.75)" }, { time: bar.time, value: buy }];
  }

  setVolume() {
    const a: any[] = [], b: any[] = [];
    for (let i = 0; i < this.data.length; i++) { const [x, y] = this.volPoint(i); a.push(x); b.push(y); }
    this.volAll.setData(a); this.volBuy.setData(b);
  }

  // ---------------------------------------------------------------- overlays (trader request 2026-12-21)
  /** Footprint of bar i: the 1-min cells it covers merged by price, or undefined without tick data. */
  fpFor(i: number): FpRow[] | undefined {
    if (this.tf === "5s" || this.tf === "1d") return undefined;
    const t0 = this.ep[i];
    if (t0 === undefined) return undefined;
    const n = this.sec / 60;
    if (n === 1) return this.getFp(t0);
    const m = new Map<number, FpRow>();
    for (let k = 0; k < n; k++) {
      for (const r of this.getFp(t0 + k * 60) || []) {
        const c = m.get(r[0]);
        if (c) { c[1] += r[1]; c[2] += r[2]; c[3] += r[3]; } else m.set(r[0], [r[0], r[1], r[2], r[3]]);
      }
    }
    return m.size ? [...m.values()] : undefined;
  }

  drawOverlays() {
    const dpr = window.devicePixelRatio || 1;
    const W = this.el.clientWidth, H = this.el.clientHeight;
    for (const c of [this.under, this.over]) {
      if (c.width !== Math.round(W * dpr) || c.height !== Math.round(H * dpr)) {
        c.width = Math.round(W * dpr); c.height = Math.round(H * dpr);
        c.style.width = `${W}px`; c.style.height = `${H}px`;
      }
    }
    const u = this.under.getContext("2d")!, o = this.over.getContext("2d")!;
    u.setTransform(dpr, 0, 0, dpr, 0, 0); o.setTransform(dpr, 0, 0, dpr, 0, 0);
    u.clearRect(0, 0, W, H); o.clearRect(0, 0, W, H);
    const ts = this.chart.timeScale();
    const pw = ts.width(), ph = this.chart.paneSize(0).height;
    const n = this.data.length, vr = ts.getVisibleLogicalRange();
    const c0 = ts.logicalToCoordinate(0 as any), c1 = ts.logicalToCoordinate(1 as any);
    if (!n || !vr || c0 === null || c1 === null || !pw || !ph) return;
    const sp = c1 - c0, xOf = (i: number) => c0 + i * sp;
    const i0 = Math.max(0, Math.floor(vr.from)), i1 = Math.min(n - 1, Math.ceil(vr.to));
    u.save(); u.beginPath(); u.rect(0, 0, pw, ph); u.clip();
    o.save(); o.beginPath(); o.rect(0, 0, pw, ph); o.clip();
    // ---- session shading: pre-market blue, after hours purple, overnight darker; regular hours plain
    if (this.tf !== "1d") {
      const kind = (t: number) => { const s = ((t % 86400) + 86400) % 86400; return s < 14400 || s >= 72000 ? 3 : s < 34200 ? 1 : s < 57600 ? 0 : 2; };
      const fill = ["", "rgba(56,104,190,0.13)", "rgba(132,76,190,0.13)", "rgba(20,24,40,0.45)"];
      let start = i0, k = kind(this.data[i0].time);
      for (let i = i0 + 1; i <= i1 + 1; i++) {
        const kk = i <= i1 ? kind(this.data[i].time) : -1;
        if (kk !== k) {
          if (k > 0) { u.fillStyle = fill[k]; u.fillRect(xOf(start) - sp / 2, 0, (i - start) * sp, ph); }
          start = i; k = kk;
        }
      }
    }
    const top = this.candles.coordinateToPrice(0) as number | null, bot = this.candles.coordinateToPrice(ph) as number | null;
    if (top === null || bot === null || top <= bot) { u.restore(); o.restore(); this.drawMarkers(o, pw); return; }
    const pxPer = ph / (top - bot);
    const nice = [0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10];
    const stepFor = (minPx: number) => nice.find((s) => s * pxPer >= minPx) ?? 10;
    // ---- volume profile of the visible bars (exact from footprint cells, else spread over the bar's range)
    if (this.profileOn && this.tf !== "1d") {
      const step = stepFor(4);
      const vol = new Map<number, number>();
      const add = (p: number, v: number) => { const b = Math.floor(p / step + 1e-9); vol.set(b, (vol.get(b) ?? 0) + v); };
      for (let i = i0; i <= i1; i++) {
        const fp = this.fpFor(i), b = this.data[i];
        if (fp) { for (const r of fp) add(r[0], r[1] + r[2] + r[3]); continue; }
        const v = b.volume ?? 0;
        if (!v) continue;
        const lo = Math.floor(b.low / step + 1e-9), hi = Math.floor(b.high / step + 1e-9), cnt = hi - lo + 1;
        for (let q = lo; q <= hi; q++) vol.set(q, (vol.get(q) ?? 0) + v / cnt);
      }
      let max = 0, poc = 0;
      for (const [q, v] of vol) if (v > max) { max = v; poc = q; }
      if (max > 0) {
        const wMax = pw * 0.22;
        for (const [q, v] of vol) {
          const y1 = this.candles.priceToCoordinate(q * step) as number | null, y2 = this.candles.priceToCoordinate((q + 1) * step) as number | null;
          if (y1 === null || y2 === null) continue;
          const w = (v / max) * wMax;
          u.fillStyle = q === poc ? "rgba(225,225,225,0.30)" : "rgba(200,205,210,0.15)";
          u.fillRect(pw - w, Math.min(y1, y2) + 0.5, w, Math.max(1, Math.abs(y1 - y2) - 1));
        }
      }
    }
    u.restore();
    // ---- footprint: sold at bid x bought at ask per price, imbalances, POC, delta under the bar
    if (this.fpOn) {
      if (this.tf === "5s" || this.tf === "1d") this.hint(o, "Footprint works on the 1, 5 and 15-min charts");
      else {
        const text = sp >= 50;
        const step = stepFor(text ? 13 : 3);
        let any = false;
        o.font = `${sp >= 64 ? 10 : 9}px ui-monospace, Consolas, monospace`;
        o.textBaseline = "middle";
        const k = (x: number) => (x >= 10000 ? `${Math.round(x / 1000)}k` : x >= 1000 ? `${(x / 1000).toFixed(1)}k` : `${x}`);
        for (let i = i0; i <= i1; i++) {
          const fp = this.fpFor(i);
          if (!fp) continue;
          any = true;
          const cells = new Map<number, [number, number]>();
          for (const r of fp) {
            const q = Math.floor(r[0] / step + 1e-9), c = cells.get(q) ?? [0, 0];
            c[0] += r[2] + r[3] / 2; c[1] += r[1] + r[3] / 2;          // [sold, bought]; between-trades split
            cells.set(q, c);
          }
          let max = 0, poc = 0, delta = 0;
          for (const [q, [sl, bt]] of cells) { delta += bt - sl; if (sl + bt > max) { max = sl + bt; poc = q; } }
          const w = Math.max(3, sp * 0.9), x0 = xOf(i) - w / 2;
          for (const [q, [sl, bt]] of cells) {
            const ya = this.candles.priceToCoordinate((q + 1) * step) as number | null, yb = this.candles.priceToCoordinate(q * step) as number | null;
            if (ya === null || yb === null) continue;
            const h = Math.max(1, yb - ya - 1), a = 0.12 + 0.5 * ((sl + bt) / max);
            o.fillStyle = bt >= sl ? `rgba(38,166,154,${a.toFixed(2)})` : `rgba(239,83,80,${a.toFixed(2)})`;
            o.fillRect(x0, ya + 0.5, w, h);
            if (q === poc) { o.strokeStyle = "#e3b341"; o.lineWidth = 1; o.strokeRect(x0 + 0.5, ya + 1, w - 1, h - 1); }
            if (!text) continue;
            const buyImb = bt >= 3 * Math.max(1, sl), sellImb = sl >= 3 * Math.max(1, bt);
            o.fillStyle = sellImb ? "#ff8a80" : "#e6edf3";
            o.textAlign = "right";
            o.fillText(k(Math.round(sl)), x0 + w / 2 - 4, ya + h / 2 + 0.5);
            o.fillStyle = "#7d8590"; o.textAlign = "center"; o.fillText("×", x0 + w / 2, ya + h / 2 + 0.5);
            o.fillStyle = buyImb ? "#69f0ae" : "#e6edf3";
            o.textAlign = "left";
            o.fillText(k(Math.round(bt)), x0 + w / 2 + 4, ya + h / 2 + 0.5);
          }
          const yl = this.candles.priceToCoordinate(this.data[i].low) as number | null;
          if (yl !== null && sp >= 30) {
            o.textAlign = "center";
            o.fillStyle = delta >= 0 ? "#69f0ae" : "#ff8a80";
            o.fillText(`Δ${delta >= 0 ? "+" : "−"}${k(Math.abs(Math.round(delta)))}`, xOf(i), yl + 10);
          }
        }
        if (!any) this.hint(o, "Footprint: no trade-by-trade data on these candles (it builds from when the app streams this ticker)");
        else if (!text) this.hint(o, "Footprint: zoom in (mouse wheel) to read sold × bought at each price");
      }
    }
    o.restore();
    this.drawVolumeExtras(o, pw, ph, i0, i1, xOf, sp);
    if (this.patOn) { this.drawPatterns(o, pw); this.drawFpSignals(o, pw); } else this.fpHits = [];
    this.drawMarkers(o, pw);
  }

  /** Pattern tags at their bars: ▲ green above-the-low for up signals, ▼ red for down; bold when measured as an edge. */
  drawPatterns(o: CanvasRenderingContext2D, pw: number) {
    if (!this.patterns.length || this.tf === "1d") return;
    o.font = "10px system-ui, sans-serif"; o.textAlign = "center"; o.textBaseline = "middle";
    const stack = new Map<number, number>();
    for (const p of this.patterns) {
      if (p.tf !== this.tf && !(this.tf === "5s" && p.tf === "1m")) continue;      // each chart shows its own timeframe's
      const t = p.bar_t - (p.bar_t % this.sec);
      const i = this.ep.indexOf(t);
      if (i < 0) continue;
      const x = this.tx(this.data[i].time);
      const bar = this.data[i];
      const y0 = this.candles.priceToCoordinate(p.dir > 0 ? bar.low : bar.high) as number | null;
      if (x === null || y0 === null || x < 0 || x > pw) continue;
      const k = stack.get(i * p.dir) ?? 0;
      stack.set(i * p.dir, k + 1);
      const y = y0 + p.dir * (12 + 12 * k);
      const edge = p.stats?.edge;
      o.fillStyle = p.dir > 0 ? (edge ? "#69f0ae" : "rgba(105,240,174,0.6)") : (edge ? "#ff8a80" : "rgba(255,138,128,0.6)");
      o.font = `${edge ? "bold " : ""}10px system-ui, sans-serif`;
      o.fillText(`${p.dir > 0 ? "▲" : "▼"}${p.short}${p.flow > 0 ? "+" : p.flow < 0 ? "−" : ""}`, x, y);
    }
  }

  /** Footprint entry signals: a diamond past the bar's high (short) or low (long) with its short name. Faded until
   *  the signal has enough recorded examples; hidden only when a clicked target is under 2.5R. Hover for details. */
  drawFpSignals(o: CanvasRenderingContext2D, pw: number) {
    this.fpHits = [];
    if (!this.fpSigs.length || this.tf === "1d") return;
    const tr = this.targetR();
    if (tr !== null && tr < 2.5) return;
    o.font = "bold 10px system-ui, sans-serif"; o.textBaseline = "middle"; o.textAlign = "left";
    const stack = new Map<number, number>();
    for (const sg of this.fpSigs) {
      if (sg.tf !== this.tf && !(this.tf === "5s" && sg.tf === "1m")) continue;
      const t = sg.bar_t - (sg.bar_t % this.sec);
      const i = this.ep.indexOf(t);
      if (i < 0) continue;
      const x = this.tx(this.data[i].time);
      const bar = this.data[i];
      const y0 = this.candles.priceToCoordinate(sg.dir > 0 ? bar.low : bar.high) as number | null;
      if (x === null || y0 === null || x < 0 || x > pw) continue;
      const k = stack.get(i * sg.dir) ?? 0;
      stack.set(i * sg.dir, k + 1);
      const y = y0 + sg.dir * (26 + 14 * k);             // past the pattern tags
      const ok = sg.stats?.enough;
      const col = sg.dir > 0 ? "#00e676" : "#ff1744";
      o.globalAlpha = ok ? 1 : 0.75;
      o.beginPath(); o.moveTo(x, y - 6); o.lineTo(x + 6, y); o.lineTo(x, y + 6); o.lineTo(x - 6, y); o.closePath();
      o.fillStyle = col; o.fill(); o.lineWidth = 1.5; o.strokeStyle = sg.stats?.edge ? "#ffd54f" : "#0b0e11"; o.stroke();
      o.fillStyle = col; o.fillText(sg.short, x + 8, y);
      o.globalAlpha = 1;
      this.fpHits.push({ x, y, s: sg });
    }
  }

  /** Hover text for a footprint signal near the mouse, or "". */
  fpText(px: number, py: number): string {
    let best: any = null, bd = 11;
    for (const h of this.fpHits) { const d = Math.hypot(h.x - px, h.y - py); if (d < bd) { bd = d; best = h.s; } }
    if (!best) return "";
    const st = best.stats || {};
    const rec = st.enough
      ? `worked ${Math.round(st.rate * 100)}% (1 ATR in its direction before 1 ATR against; base ${st.base == null ? "—" : Math.round(st.base * 100) + "%"}), ${st.n} signals over ${st.days} ticker-days${st.edge ? " · <b>measured edge</b>" : ""}`
      : `not enough data yet (${st.n ?? 0} of 30 signals, ${st.days ?? 0} of 10 ticker-days)`;
    const tr = this.targetR();
    return `<div class="fptip"><b class="${best.dir > 0 ? "up" : "down"}">${best.dir > 0 ? "▲ long" : "▼ short"} · ${esc(best.label)}</b> (${best.tf})` +
      `<div>${esc(best.reason || "")}</div><div>suggested stop <b>${Number(best.stop).toFixed(2)}</b> · ${tr === null ? "no target set" : `target ${tr.toFixed(1)}R`}</div>` +
      `<div class="muted">${rec}. Guidance only: it never places or blocks a trade.</div></div>`;
  }

  /** Dollar volume of bar i: price × shares at each price where tick data exists, else typical price × volume. */
  dollars(i: number): number {
    const last = i >= this.data.length - 2;                 // the forming bar (and the one before) still change
    const hit = last ? undefined : this.dCache.get(i);
    if (hit !== undefined) return hit;
    const fp = this.fpFor(i);
    const b = this.data[i];
    const v = fp ? fp.reduce((a, r) => a + r[0] * (r[1] + r[2] + r[3]), 0) : ((b.high + b.low + b.close) / 3) * (b.volume ?? 0);
    if (!last) this.dCache.set(i, v);
    return v;
  }

  /** $ volume against the 20 bars before it (this chart's timeframe). */
  dollarRatio(i: number): number | null {
    if (i < 5) return null;
    let sum = 0, n = 0;
    for (let k = Math.max(0, i - 20); k < i; k++) { sum += this.dollars(k); n++; }
    const avg = sum / n;
    return avg > 0 ? this.dollars(i) / avg : null;
  }

  /** Volume scale on the right axis, and boxes over bars whose $ volume is well above normal. */
  drawVolumeExtras(o: CanvasRenderingContext2D, pw: number, ph: number, i0: number, i1: number, xOf: (i: number) => number, sp: number) {
    let max = 0;
    for (let i = i0; i <= i1; i++) max = Math.max(max, this.data[i].volume ?? 0);
    const volTop = ph * 0.84;
    if (max > 0) {
      o.font = "10px ui-monospace, Consolas, monospace"; o.textAlign = "left"; o.textBaseline = "middle";
      for (const f of [1, 0.5]) {
        const y = ph - (ph - volTop) * f;
        o.fillStyle = "#7d8590"; o.fillRect(pw, y, 4, 1);
        o.fillText(kfmt(max * f), pw + 6, y);
      }
    }
    if (this.tf === "1d") return;
    const mult = this.spikeMult;
    const spikes: [number, number][] = [];
    for (let i = i0; i <= i1; i++) {
      const r = this.dollarRatio(i);
      if (r !== null && r >= mult) spikes.push([i, r]);
    }
    // when candles are narrow, only the biggest few get a box
    const keep = sp >= 40 ? spikes : spikes.sort((a, b) => b[1] - a[1]).slice(0, Math.max(3, Math.floor(pw / 160)));
    o.font = "bold 10px ui-monospace, Consolas, monospace"; o.textAlign = "center"; o.textBaseline = "middle";
    for (const [i, r] of keep) {
      const b = this.data[i], v = b.volume ?? 0, split = this.split(i);
      const yv = volTop + (ph - volTop) * (1 - v / Math.max(1, max));
      const buyPct = split && split[0] + split[1] > 0 ? split[0] / (split[0] + split[1]) : null;
      const side = buyPct == null ? "" : buyPct >= 0.6 ? ` buy ${Math.round(buyPct * 100)}%` : buyPct <= 0.4 ? ` sell ${Math.round((1 - buyPct) * 100)}%` : " mixed";
      const txt = `$${kfmt(this.dollars(i))} ${r.toFixed(1)}×${side}`;
      const w = o.measureText(txt).width + 8, x = Math.min(pw - w / 2, Math.max(w / 2, xOf(i))), y = yv - 12;
      o.fillStyle = buyPct == null ? "rgba(139,148,158,0.9)" : buyPct >= 0.6 ? "rgba(15,61,46,0.95)" : buyPct <= 0.4 ? "rgba(74,31,31,0.95)" : "rgba(61,50,20,0.95)";
      o.strokeStyle = buyPct == null ? "#c9d1d9" : buyPct >= 0.6 ? "#26a69a" : buyPct <= 0.4 ? "#ef5350" : "#e3b341";
      o.lineWidth = 1;
      o.fillRect(x - w / 2, y - 8, w, 16); o.strokeRect(x - w / 2 + 0.5, y - 7.5, w - 1, 15);
      o.fillStyle = "#e6edf3"; o.fillText(txt, x, y + 0.5);
    }
  }

  /** Hover line for the candle readout: volume, bought/sold and $ volume. */
  volText(time: number): string {
    const i = this.data.findIndex((b) => b.time === time);
    if (i < 0) return "";
    const b = this.data[i], sp = this.split(i), r = this.dollarRatio(i);
    const bs = sp ? ` <span class="up">bought ${kfmt(sp[0])}</span> / <span class="down">sold ${kfmt(sp[1])}</span>` : "";
    return `<div>Vol <b>${kfmt(b.volume ?? 0)}</b>${bs} · $${kfmt(this.dollars(i))}${r != null ? ` (${r.toFixed(1)}× avg)` : ""}</div>`;
  }

  hint(o: CanvasRenderingContext2D, msg: string) {
    o.font = "11px system-ui, sans-serif"; o.textAlign = "left"; o.textBaseline = "top";
    const w = o.measureText(msg).width + 10;
    o.fillStyle = "rgba(16,20,24,0.85)"; o.fillRect(6, 6, w, 17);
    o.fillStyle = "#e3b341"; o.fillText(msg, 11, 8);
  }

  /** Entry (filled) and exit (ring) circles with the trade label and price; each trade has its own colour. */
  drawMarkers(o: CanvasRenderingContext2D, pw: number) {
    if (!this.markers.length) return;
    const placed: [number, number, number, number][] = [];
    o.font = "bold 11px ui-monospace, Consolas, monospace"; o.textBaseline = "middle"; o.textAlign = "left";
    for (const mk of this.markers) {
      const x = this.tx(ct(mk.t)), y = this.candles.priceToCoordinate(mk.price) as number | null;
      if (x === null || y === null || x < -10 || x > pw + 10) continue;
      o.beginPath();
      if (mk.short) {
        const d = mk.buy ? -1 : 1;                     // buy: points up; sell: points down
        o.moveTo(x, y + 6 * d); o.lineTo(x - 6, y - 5 * d); o.lineTo(x + 6, y - 5 * d); o.closePath();
      } else o.arc(x, y, 5, 0, Math.PI * 2);
      if (!mk.entry) { o.fillStyle = mk.color; o.fill(); o.strokeStyle = "#0b0e11"; o.lineWidth = 1.5; o.stroke(); }
      else { o.strokeStyle = mk.color; o.lineWidth = 2.5; o.stroke(); }
      const txt = `${mk.label} ${mk.price.toFixed(2)}`;
      const w = o.measureText(txt).width + 6;
      let ly = y;
      for (let tries = 0; tries < 6 && placed.some(([px, py, pw2, ph2]) => x + 8 < px + pw2 && x + 8 + w > px && ly - 7 < py + ph2 && ly + 7 > py); tries++) ly += 14;
      placed.push([x + 8, ly - 7, w, 14]);
      o.fillStyle = "rgba(11,14,17,0.85)"; o.fillRect(x + 8, ly - 7, w, 14);
      o.fillStyle = mk.color; o.fillText(txt, x + 11, ly + 0.5);
    }
  }

  /** The chart as a PNG with the shading, profile, footprint and trade circles (the library's own picture has none). */
  composeShot(maxW = 0): string {
    const shot = this.chart.takeScreenshot();
    const scale = maxW && shot.width > maxW ? maxW / shot.width : 1;
    const c = document.createElement("canvas");
    c.width = Math.round(shot.width * scale); c.height = Math.round(shot.height * scale);
    const g = c.getContext("2d")!;
    g.fillStyle = "#101418"; g.fillRect(0, 0, c.width, c.height);
    g.drawImage(this.under, 0, 0, c.width, c.height);
    g.drawImage(shot, 0, 0, c.width, c.height);
    g.drawImage(this.over, 0, 0, c.width, c.height);
    return c.toDataURL("image/png");
  }

  setFootprint(on: boolean) {
    this.fpOn = on;
    this.candles.applyOptions(on
      ? { upColor: "rgba(38,166,154,0.28)", downColor: "rgba(239,83,80,0.28)", wickUpColor: "rgba(38,166,154,0.5)", wickDownColor: "rgba(239,83,80,0.5)" }
      : { upColor: "#26a69a", downColor: "#ef5350", wickUpColor: "#26a69a", wickDownColor: "#ef5350" });
    this.ovDirty = true;
  }

  /** Show the crosshair where another chart's cursor is (same time and price). */
  showCrosshair(time: number | null, price: number | null) {
    this.syncing = true;
    try {
      const y = price === null ? null : this.candles.priceToCoordinate(price);
      if (y === null || price === null) this.xhair.classList.add("hidden");
      else {
        this.xhair.style.top = `${y}px`;
        this.xhair.innerHTML = `<span>${price.toFixed(2)}</span>`;
        this.xhair.classList.remove("hidden");
      }
      const t = time === null ? null : this.snap(time);
      const range = this.chart.timeScale().getVisibleRange();
      const x = time === null ? null : this.tx(time);
      const inView = x !== null && x >= 0 && x <= this.chart.timeScale().width();
      if (inView) { this.vline.style.left = `${x}px`; this.vline.classList.remove("hidden"); } else this.vline.classList.add("hidden");
      if (t === null || price === null || !this.data.length || !range || t < (range.from as number) || t > (range.to as number)) {
        this.chart.clearCrosshairPosition();
      } else {
        const tt = Math.max(this.data[0].time, Math.min(t, this.data[this.data.length - 1].time));
        this.chart.setCrosshairPosition(price, tt as UTCTimestamp, this.candles);
      }
    } catch { /* time not on this chart */ }
    this.syncing = false;
  }

  // ---------------------------------------------------------------- hit testing and dragging
  /** Time to a fractional bar position: between bars it interpolates, past either end it extends at this chart's bar size. */
  toLogical(t: number): number | null {
    const d = this.data, n = d.length;
    if (!n) return null;
    if (t <= d[0].time) return (t - d[0].time) / this.sec;
    if (t >= d[n - 1].time) return n - 1 + (t - d[n - 1].time) / this.sec;
    let lo = 0, hi = n - 1;
    while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (d[mid].time <= t) lo = mid; else hi = mid; }
    return lo + (t - d[lo].time) / (d[hi].time - d[lo].time);
  }

  fromLogical(l: number): number | null {
    const d = this.data, n = d.length;
    if (!n) return null;
    if (l <= 0) return d[0].time + l * this.sec;
    if (l >= n - 1) return d[n - 1].time + (l - (n - 1)) * this.sec;
    const i = Math.floor(l);
    return d[i].time + (l - i) * (d[i + 1].time - d[i].time);
  }

  tx(t: number): number | null {
    const l = this.toLogical(t);
    const ts = this.chart.timeScale();
    const c0 = ts.logicalToCoordinate(0 as any), c1 = ts.logicalToCoordinate(1 as any);
    return l === null || c0 === null || c1 === null ? null : c0 + l * (c1 - c0);
  }

  xt(x: number): number | null {
    // coordinateToLogical rounds to whole bars; work out the fraction from the bar spacing so lines follow the mouse
    const ts = this.chart.timeScale();
    const c0 = ts.logicalToCoordinate(0 as any), c1 = ts.logicalToCoordinate(1 as any);
    if (c0 === null || c1 === null || c1 === c0) return null;
    return this.fromLogical((x - c0) / (c1 - c0));
  }

  xy(t: number, p: number): [number, number] | null {
    const x = this.tx(t);
    const y = this.candles.priceToCoordinate(p);
    return x === null || y === null ? null : [x, y];
  }

  /** The trend line's two ends on screen; an extended line runs on to the right edge. */
  trendEnds(d: Drawing & { kind: "trend" }): { a: [number, number]; b: [number, number]; far: [number, number] } | null {
    const a = this.xy(d.t1, d.p1), b = this.xy(d.t2, d.p2);
    if (!a || !b) return null;
    const [l, r] = a[0] <= b[0] ? [a, b] : [b, a];
    let far = r;
    if (d.ext && r[0] > l[0]) {
      const w = this.chart.timeScale().width();
      far = [w, l[1] + ((r[1] - l[1]) * (w - l[0])) / (r[0] - l[0])];
      if (far[0] < r[0]) far = r;
    }
    return { a, b, far: d.ext ? far : (a[0] <= b[0] ? b : a) };
  }

  hitTest(x: number, y: number): DragState | null {
    if (this.measure && !this.measureBox.classList.contains("hidden")) {
      const b = this.measureBox;
      const l = b.offsetLeft, t = b.offsetTop, rgt = l + b.offsetWidth, btm = t + b.offsetHeight;
      if (Math.hypot(x - l, y - btm) <= 9) return { kind: "measure-corner", corner: "bl" };
      if (Math.hypot(x - rgt, y - t) <= 9) return { kind: "measure-corner", corner: "tr" };
    }
    for (const d of this.getDrawings()) {
      if (d.kind === "hline") {
        const c = this.candles.priceToCoordinate(d.price);
        if (c !== null && Math.abs(c - y) <= 5) return { kind: "hline", id: d.id };
        continue;
      }
      const e = this.trendEnds(d);
      if (!e) continue;
      const { a, b } = e;
      if (Math.hypot(x - a[0], y - a[1]) <= 8) return { kind: "trend-end", id: d.id, end: 1 };
      if (Math.hypot(x - b[0], y - b[1]) <= 8) return { kind: "trend-end", id: d.id, end: 2 };
      const s0 = a[0] <= b[0] ? a : b, s1 = e.far;
      const len2 = (s1[0] - s0[0]) ** 2 + (s1[1] - s0[1]) ** 2;
      const u = len2 ? Math.max(0, Math.min(1, ((x - s0[0]) * (s1[0] - s0[0]) + (y - s0[1]) * (s1[1] - s0[1])) / len2)) : 0;
      if (Math.hypot(x - (s0[0] + u * (s1[0] - s0[0])), y - (s0[1] + u * (s1[1] - s0[1]))) <= 5) {
        return { kind: "trend-move", id: d.id, x0: x, y0: y, orig: { x1: a[0], y1: a[1], x2: b[0], y2: b[1] } };
      }
    }
    for (const [name, price] of this.draggable()) {
      const c = this.candles.priceToCoordinate(price);
      if (c !== null && Math.abs(c - y) <= 7) return { kind: "line", name, price };
    }
    return null;
  }

  dragTo(x: number, y: number) {
    const d = this.drag!;
    const p = this.candles.coordinateToPrice(y) as number | null;
    const toT = (px: number) => this.xt(px);
    if (d.kind === "line") {
      if (p === null) return;
      d.price = Math.round(p * 100) / 100;
      this.lines.get(d.name)?.applyOptions({ price: d.price });
      this.onDragMove(d.name, d.price);
      return;
    }
    if (d.kind === "measure-corner") {
      const m = this.measure, t = toT(x);
      if (!m || p === null || t === null) return;
      // bottom-left moves the earlier time and the lower price; top-right the later time and the higher price
      const early = m.t1 <= m.t2 ? 1 : 2, low = m.p1 <= m.p2 ? 1 : 2;
      const tk = (d.corner === "bl") === (early === 1) ? "t1" : "t2";
      const pk = (d.corner === "bl") === (low === 1) ? "p1" : "p2";
      (m as any)[tk] = t; (m as any)[pk] = Math.round(p * 100) / 100;
      this.drawMeasure();
      return;
    }
    const dr = this.getDrawings().find((g) => g.id === d.id);
    if (!dr) return;
    if (d.kind === "hline" && dr.kind === "hline") {
      if (p !== null) dr.price = p;
    } else if (dr.kind === "trend") {
      if (d.kind === "trend-end") {
        const t = toT(x);
        if (t === null || p === null) return;
        if (d.end === 1) { dr.t1 = t; dr.p1 = p; } else { dr.t2 = t; dr.p2 = p; }
      } else if (d.kind === "trend-move") {
        const dx = x - d.x0, dy = y - d.y0;
        const t1 = toT(d.orig.x1 + dx), t2 = toT(d.orig.x2 + dx);
        const p1 = this.candles.coordinateToPrice(d.orig.y1 + dy) as number | null;
        const p2 = this.candles.coordinateToPrice(d.orig.y2 + dy) as number | null;
        if (t1 === null || t2 === null || p1 === null || p2 === null) return;
        Object.assign(dr, { t1, t2, p1, p2 });
      }
    }
    if (dr.kind === "hline") this.renderDrawings();   // trend lines redraw every frame on every chart
  }

  // ---------------------------------------------------------------- drawing tools
  setTool(t: "hline" | "trend" | "measure" | null) {
    this.tool = t;
    this.anchor = null;
    if (t === "measure" || t === null) { this.measure = null; this.drawMeasure(); }
    this.onTool(t === "hline" ? "Click the chart to place a horizontal line (Esc cancels)"
      : t === "trend" ? "Click the start, then the end of the trend line (Esc cancels)"
      : t === "measure" ? "Click a peak, then a trough (or the other way) to measure (Esc cancels)" : "");
  }

  toolClick(x: number, y: number) {
    const price = this.candles.coordinateToPrice(y) as number | null;
    const time = this.xt(x);
    if (price === null) return;
    const p = Math.round(price * 100) / 100;
    if (this.tool === "hline") {
      this.tool = null;
      return this.addDrawing({ id: 0, kind: "hline", price: p });
    }
    if (time === null) return this.onTool("Wait for the chart to load, then click again");
    if (!this.anchor) { this.anchor = { time, price: p }; return; }
    if (this.tool === "trend") {
      const ax = this.tx(this.anchor.time);
      if (ax !== null && Math.abs(ax - x) < 3) return;
      const a = this.anchor;
      this.tool = null; this.anchor = null;
      return this.addDrawing({ id: 0, kind: "trend", t1: a.time, p1: a.price, t2: time, p2: p });
    }
    if (this.tool === "measure") {
      this.measure = { t1: this.anchor.time, p1: this.anchor.price, t2: time, p2: p };
      this.tool = null;                                   // the box stays; drag its corners to adjust
      this.drawMeasure();
    }
  }

  /** Draw every shared drawing on this chart (snapped to this chart's bars). */
  renderDrawings() {
    const keep = new Set<number>();
    for (const d of this.getDrawings()) {
      keep.add(d.id);
      let r = this.drawn.get(d.id);
      if (!r) { r = {}; this.drawn.set(d.id, r); }
      if (d.kind === "hline") {
        if (r.line) r.line.applyOptions({ price: d.price });
        else r.line = this.candles.createPriceLine({ price: d.price, color: "#e6edf3", lineWidth: 1, lineStyle: LineStyle.Solid, axisLabelVisible: true, title: "line" });
        continue;
      }
    }
    for (const [id, r] of [...this.drawn]) {
      if (keep.has(id)) continue;
      if (r.line) this.candles.removePriceLine(r.line);
      this.drawn.delete(id);
    }
  }

  /** Trend lines on the SVG overlay, clipped to the plot; handles show on hover or while dragging. */
  drawTrends() {
    const ts = this.chart.timeScale();
    const w = ts.width(), h = this.chart.paneSize(0).height;
    this.svg.setAttribute("width", `${w}`); this.svg.setAttribute("height", `${h}`);
    let out = "";
    const active = this.drag && (this.drag.kind === "trend-end" || this.drag.kind === "trend-move") ? this.drag.id : this.hover;
    for (const d of this.getDrawings()) {
      if (d.kind !== "trend") continue;
      const e = this.trendEnds(d);
      if (!e) continue;
      const s0 = e.a[0] <= e.b[0] ? e.a : e.b;
      out += `<line x1="${s0[0]}" y1="${s0[1]}" x2="${e.far[0]}" y2="${e.far[1]}" stroke="#e6edf3" stroke-width="2"/>`;
      // % from the earlier end to the later one: up green, down red
      const [pa, pb] = d.t1 <= d.t2 ? [d.p1, d.p2] : [d.p2, d.p1];
      const pct = pa ? ((pb - pa) / pa) * 100 : 0;
      const end = e.a[0] <= e.b[0] ? e.b : e.a;
      out += `<text x="${end[0] + 6}" y="${end[1] + (pct >= 0 ? -6 : 14)}" fill="${pct >= 0 ? "#26a69a" : "#ef5350"}" font-size="12" font-family="ui-monospace, Consolas, monospace" font-weight="700" paint-order="stroke" stroke="#101418" stroke-width="3">${pct >= 0 ? "+" : ""}${pct.toFixed(1)}%</text>`;
      if (d.id === active) for (const q of [e.a, e.b]) out += `<circle cx="${q[0]}" cy="${q[1]}" r="4.5" fill="#101418" stroke="#58a6ff" stroke-width="2"/>`;
    }
    if (out !== this.svgHtml) { this.svgHtml = out; this.svg.innerHTML = out; }
  }

  drawMeasure() {
    const m = this.measure, box = this.measureBox;
    if (!m) { box.classList.add("hidden"); return; }
    const a = this.xy(m.t1, m.p1), b = this.xy(m.t2, m.p2);
    if (!a || !b) { box.classList.add("hidden"); return; }
    const d = m.p2 - m.p1, pct = (d / m.p1) * 100;
    const secs = Math.abs(m.t2 - m.t1);
    const dur = secs >= 86400 ? `${Math.round(secs / 86400)} days` : secs >= 3600 ? `${Math.floor(secs / 3600)}h ${Math.round((secs % 3600) / 60)}m`
      : secs >= 60 ? `${Math.round(secs / 60)} min` : `${secs}s`;
    const bars = Math.round(secs / this.sec);
    box.className = `measure ${d >= 0 ? "up" : "down"}`;
    box.style.left = `${Math.min(a[0], b[0])}px`; box.style.top = `${Math.min(a[1], b[1])}px`;
    box.style.width = `${Math.max(2, Math.abs(b[0] - a[0]))}px`; box.style.height = `${Math.max(2, Math.abs(b[1] - a[1]))}px`;
    box.innerHTML = `<span>${d >= 0 ? "+" : ""}${d.toFixed(2)} (${pct >= 0 ? "+" : ""}${pct.toFixed(1)}%) · ${bars} bars · ${dur}</span><i class="h bl"></i><i class="h tr"></i>`;
  }

  // ---------------------------------------------------------------- data
  setBars(bars: Bar[]) {
    this.ep = bars.map((b) => b.time);
    this.dCache.clear();
    this.data = bars.map((b) => ({ ...b, time: ct(b.time) }));
    this.ovDirty = true;
    this.candles.setData(this.data as any);
    this.setVolume();
    this.renderDrawings();
    this.drawMeasure();
  }

  updateBar(b: Bar | null) {
    if (!b) return;
    const bar = { ...b, time: ct(b.time) };
    const last = this.data[this.data.length - 1];
    if (last && bar.time < last.time) return;
    if (last && bar.time === last.time) this.data[this.data.length - 1] = bar;
    else { this.data.push(bar); this.ep.push(b.time); }
    this.candles.update(bar as any);
    const i = this.data.length - 1, v = this.volPoint(i);
    this.volAll.update(v[0] as any); this.volBuy.update(v[1] as any);
  }

  setVwap(segments: { time: number; value: number }[][]) {
    if (this.tf === "1d") { this.vwapOld.setData([]); this.vwapNow.setData([]); return; }
    const bucket = this.sec;
    const norm = (seg: { time: number; value: number }[]) => {
      const m = new Map<number, number>();
      for (const p of seg) m.set(p.time - (p.time % bucket), p.value);
      return [...m.entries()].map(([t, v]) => ({ time: ct(t), value: v }));
    };
    const old: any[] = [];
    segments.slice(0, -1).forEach((s) => { old.push(...norm(s)); if (s.length) old.push({ time: ct(s[s.length - 1].time - (s[s.length - 1].time % bucket) + bucket) }); });
    // only at candle times: points without a candle would shift the chart's bar positions (and the overlays)
    const have = new Set(this.data.map((b) => b.time));
    const uniq = new Map<number, any>();
    for (const p of old) if (have.has(p.time as number)) uniq.set(p.time as number, p);
    this.vwapOld.setData([...uniq.values()].sort((a, b) => a.time - b.time));
    this.vwapNow.setData(segments.length ? norm(segments[segments.length - 1]).filter((p) => have.has(p.time as number)) : []);
  }

  updateVwap(t: number, v: number | null) {
    if (v === null || this.tf === "1d") return;
    const tt = ct(t - (t % this.sec));
    const last = this.data[this.data.length - 1];
    if (!last || tt > last.time) return;              // no candle at that time yet
    try { this.vwapNow.update({ time: tt, value: v }); } catch { /* new segment: next init redraws */ }
  }

  /** Keep a named horizontal line in sync; null removes it. */
  line(name: string, price: number | null | undefined, color: string, title: string, style = LineStyle.Solid, width: 1 | 2 | 3 = 1) {
    const cur = this.lines.get(name);
    if (this.drag && this.drag.kind === "line" && this.drag.name === name) return;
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

/** Bars of `sec` seconds built from smaller bars (epoch times). Daily bars start at ET midnight. */
function aggregateBars(bars: Bar[], sec: number): Bar[] {
  const out: Bar[] = [];
  for (const b of bars) {
    const t = sec === 86400 ? etMidnight(b.time) : b.time - (b.time % sec);
    const o = out[out.length - 1];
    if (o && o.time === t) { o.high = Math.max(o.high, b.high); o.low = Math.min(o.low, b.low); o.close = b.close; o.volume = (o.volume ?? 0) + (b.volume ?? 0); }
    else if (!o || t > o.time) out.push({ ...b, time: t });
  }
  return out;
}
function etMidnight(t: number): number {
  const local = t + etOffset(t);                 // ET wall clock as if UTC
  const mid = local - (local % 86400);
  return mid - etOffset(t);
}

// ---------------------------------------------------------------- app
class App {
  ws!: WebSocket;
  symbol = "";
  views: ChartView[] = [];
  snap: Snapshot = null;
  armMode: "trigger" | "entry" | null = null;
  thumbed = new Set<string>();     // T pressed: waiting for the trigger click, then the entry key
  pendingTrigger: number | null = null;
  keys = new KeyRouter(150);
  msgId = 0;
  updateAvailable = false;
  flipMode = false;          // choosing the risk level for a flip
  showPnl = false;           // today's P&L is hidden until clicked
  panelTf: TF[] = ["1m", "5s"];
  raw = { b5s: [] as Bar[], b1m: [] as Bar[], d1: [] as Bar[], m5: [] as Bar[], p1m: [] as Bar[], vwap: [] as any[] };
  fp = new Map<number, FpRow[]>();
  flow5 = new Map<number, [number, number]>();          // footprint cells per 1-min bar (epoch start) of the focused ticker
  panelFp = [false, false];
  panelProfile = [true, true];
  panelPat = [true, true];
  hiddenPanel: number | null = null;
  sessMarkers: Marker[] = [];
  sessTimer = 0;
  pending = new Map<number, (m: any) => void>();
  shotSlots = new Set<string>();
  drawings = new Map<string, Drawing[]>();   // per ticker, shared by every chart
  drawSeq = 1;

  constructor() {
    this.connect();
    window.addEventListener("keydown", (e) => {
      // typing in a box or a list (scan criteria, scan picker) must never fire a trading hotkey
      const tg = e.target as HTMLElement;
      if (tg && (["INPUT", "SELECT", "TEXTAREA"].includes(tg.tagName) || tg.closest?.("#scanedit"))) return;
      if (!document.getElementById("scanedit")!.classList.contains("hidden")) return;
      if (e.key === "Escape" && this.views.some((v) => v.tool || v.measure)) {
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
    document.querySelectorAll<HTMLElement>(".tabs").forEach((bar) => {
      const i = Number(bar.dataset.p);
      bar.innerHTML = TFS.map((tf) => `<button data-tf="${tf}">${TF_LABEL[tf]}</button>`).join("") +
        `<span class="sp"></span><button class="tog" data-tog="profile" title="Volume at each price for the candles on screen">Vol profile</button>` +
        `<button class="tog" data-tog="fp" title="Footprint: sold at the bid × bought at the ask at each price in each candle">Footprint</button>` +
        `<button class="tog" data-tog="pat" title="Pattern tags on the candles (▲ up / ▼ down, + flow agrees, − flow against; bold = measured edge)">Patterns</button>` +
        `<button class="layout" title="Charts side by side or stacked">${i === 0 ? "⇅ Stack" : ""}</button>` +
        `<button class="restore hidden" title="Show the other chart again">+ chart</button>` +
        `<button class="pclose" title="Close this chart (the other one gets the space)">✕</button>`;
      bar.querySelectorAll<HTMLButtonElement>("button[data-tf]").forEach((b) => (b.onclick = () => { b.blur(); this.setPanelTf(i, b.dataset.tf as TF); }));
      bar.querySelectorAll<HTMLButtonElement>("button[data-tog]").forEach((b) => (b.onclick = () => {
        b.blur();
        if (b.dataset.tog === "fp") {
          this.panelFp[i] = !this.panelFp[i];
          const v = this.views[i];
          v?.setFootprint(this.panelFp[i]);
          if (v && this.panelFp[i] && v.data.length) {
            // zoom in far enough to read the numbers (about 70 px per candle); the wheel zooms back out
            const n = v.data.length, k = Math.max(4, Math.floor((v.el.clientWidth - 70) / 70));
            v.chart.timeScale().setVisibleLogicalRange({ from: n - k, to: n + 1 } as any);
          }
        }
        else if (b.dataset.tog === "pat") { this.panelPat[i] = !this.panelPat[i]; if (this.views[i]) { this.views[i].patOn = this.panelPat[i]; this.views[i].ovDirty = true; } }
        else { this.panelProfile[i] = !this.panelProfile[i]; if (this.views[i]) { this.views[i].profileOn = this.panelProfile[i]; this.views[i].ovDirty = true; } }
        this.markTabs();
      }));
      const lay = bar.querySelector<HTMLButtonElement>(".layout")!;
      if (i !== 0) lay.remove();
      else lay.onclick = () => { lay.blur(); this.setStacked(!document.getElementById("main")!.classList.contains("stack")); };
      bar.querySelector<HTMLButtonElement>(".pclose")!.onclick = (e) => { (e.target as HTMLElement).blur(); this.hidePanel(i); };
      bar.querySelector<HTMLButtonElement>(".restore")!.onclick = (e) => { (e.target as HTMLElement).blur(); this.hidePanel(null); };
    });
    this.markTabs();
    try { if (localStorage.getItem("ta.stack") === "1") this.setStacked(true); } catch { /* storage off */ }
    try { this.bookMode = localStorage.getItem("ta.ladder") === "0" ? "book" : "ladder"; } catch { /* storage off */ }
    const sess = document.getElementById("sesstrades")!;
    sess.addEventListener("click", (e) => { if ((e.target as HTMLElement).closest("#sessclose")) this.closeSessionTrades(); });
    setInterval(() => this.dayShotClock(), 30_000);
    document.getElementById("hud")!.addEventListener("click", (e) => {
      if ((e.target as HTMLElement).closest("#daypnl")) { this.showPnl = !this.showPnl; if (this.snap) this.renderHud(this.snap); }
      if ((e.target as HTMLElement).closest("#sessbtn")) {
        const box = document.getElementById("sesstrades")!;
        if (!box.classList.contains("hidden")) this.closeSessionTrades();
        else this.send("session_trades");
      }
      if ((e.target as HTMLElement).closest("#jbtn")) window.open("journal.html", "journal");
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

  /** A command whose answer comes back to the caller instead of the usual result handling. */
  request(cmd: string, extra: Record<string, unknown> = {}): Promise<any> {
    return new Promise((res) => {
      if (this.ws.readyState !== WebSocket.OPEN) return res({ ok: false, error: "engine not connected" });
      const id = ++this.msgId;
      this.pending.set(id, res);
      this.ws.send(JSON.stringify({ cmd, symbol: this.symbol, id, ...extra }));
    });
  }

  act(a: Action) {
    switch (a.kind) {
      case "enter":
        if (this.armMode === "entry" && this.pendingTrigger != null) {
          const trigger = this.pendingTrigger;
          this.armMode = null; this.pendingTrigger = null;
          return this.send("arm", { side: a.side, big: a.big, trigger });
        }
        return this.send("enter", { side: a.side, big: a.big });
      case "exit_full": return this.send("exit_full");
      case "exit_partial": return this.send("exit_partial", { fraction: a.fraction });
      case "level_key": return this.send("level_key", { key: a.key });
      case "auto_exit": return this.send("auto_exit");
      case "flip": return this.startFlip();
      case "guard_ack": return this.send("guard_ack");
      case "stop": return this.send("stop", { which: a.which });
      case "target": return this.send("target", { r: a.r });
      case "target_size": return this.send("target_size");
      case "escape":
        if (this.armMode) { this.armMode = null; this.pendingTrigger = null; this.toast("arming cancelled", "info"); }
        return this.send("escape");
      case "panic": return this.send("panic", { all: a.all });
      case "help": return document.getElementById("help")!.classList.toggle("hidden");
      case "focus": return; // Phase 1 has one panel
      case "ticker_box": return this.openTickerBox();
      case "arm_trigger":
        this.armMode = "trigger"; this.pendingTrigger = null;
        return this.toast("Conditional entry: click the trigger price (a candle high/low or consolidation edge). Esc cancels", "info");
      case "tranche": return this.toast("tranches: Phase 2", "info");
    }
  }

  onMessage(m: any) {
    if (m.type === "init") {
      if (!this.scanDefs.length) setTimeout(() => this.loadScans(), 0);
      const switched = m.symbol !== this.symbol;
      this.symbol = m.symbol;
      this.raw = { b5s: m.bars["5s"], b1m: m.bars["1m"], d1: m.bars["1d"] || [], m5: m.bars["5m_hist"] || [], p1m: m.bars["1m_prev"] || [], vwap: m.bars.vwap };
      this.flow5 = new Map((m.bars.flow5 || []).map((r: number[]) => [r[0], [r[1], r[2]] as [number, number]]));
      this.fp = new Map(Object.entries(m.bars.fp || {}).map(([t, rows]) => [Number(t), rows as FpRow[]]));
      if (switched) this.closeSessionTrades();
      if (switched || !this.views.length) this.buildViews();
      else for (const v of this.views) this.loadView(v);
      this.render(m.snapshot);
    } else if (m.type === "update") {
      if (m.symbol !== this.symbol) return;
      mergeBar(this.raw.b5s, m.bar5s);
      mergeBar(this.raw.b1m, m.bar1m);
      for (const [t, rows] of Object.entries(m.fp_recent || {})) this.fp.set(Number(t), rows as FpRow[]);
      for (const r of m.flow5_recent || []) this.flow5.set(r[0], [r[1], r[2]]);
      for (const v of this.views) {
        if (v.tf === "5s") v.updateBar(m.bar5s);
        else if (v.tf === "1m") v.updateBar(m.bar1m);
        else if (m.bar1m) {
          const start = v.tf === "1d" ? etMidnight(m.bar1m.time) : m.bar1m.time - (m.bar1m.time % v.sec);
          const agg = aggregateBars(this.raw.b1m.filter((x) => x.time >= start), v.sec);
          v.updateBar(agg[agg.length - 1] ?? null);
        }
      }
      const t = m.bar5s?.time;
      if (t) for (const v of this.views) v.updateVwap(t, m.vwap);
      this.render(m.snapshot);
      this.renderAlerts(m.alerts);
      this.renderMovers(m.movers || [], m.scanner);
      this.renderBook(m.book, m.tape || [], m.vap || []);
      this.updateAvailable = !!m.update_available;
    } else if (m.type === "result") {
      const waiter = this.pending.get(m.id);
      if (waiter) { this.pending.delete(m.id); return waiter(m); }
      if (!m.ok) this.toast(`${m.cmd}: ${m.error}`, "warn");
      else if (m.info) this.toast(m.info, "info");
      else if (m.cmd === "enter") this.toast(`entry sent: ${m.shares} shares ${m.warnings?.join(", ") ?? ""}`, "info");
      else if (m.cmd === "target_size") this.toast(`target size ${fmtSize(m.size)}`, "info");
      else if (m.cmd === "session_trades") this.renderSessionTrades(m);
    }
  }

  buildViews() {
    for (const v of this.views) v.destroy();
    this.views = [];
    ["chart1m", "chart5s"].forEach((id, i) => this.views.push(this.makeView(document.getElementById(id)!, this.panelTf[i], i)));
  }

  makeView(el: HTMLElement, tf: TF, i: number): ChartView {
    el.innerHTML = "";
    const v = new ChartView(el, tf, this.symbol, (p) => this.onChartClick(p));
    v.getFp = (t) => this.fp.get(t);
    v.getFlow5 = (t) => this.flow5.get(t);
    v.markers = this.sessMarkers;
    v.profileOn = this.panelProfile[i];
    v.patOn = this.panelPat[i];
    if (this.panelFp[i]) v.setFootprint(true);
    v.draggable = () => this.draggableLines();
    v.describe = (bar) => this.describeCandle(bar);
    v.targetR = () => {
      const p = this.snap?.position;
      if (!p || p.target == null || !p.r || !Number(p.r)) return null;
      return Math.abs(Number(p.target) - Number(p.avg)) / Number(p.r);
    };
    v.onTool = (msg) => { if (msg) this.toast(msg, "info"); };
    v.onDragMove = (name, price) => { for (const o of this.views) if (o !== v) o.lines.get(name)?.applyOptions({ price }); };
    v.onDragEnd = (name, price) => {
      if (name === "level") this.send("level", { price });
      else if (name === "target") this.send("target", { price });
      else if (name.startsWith("ord:")) this.send("stop", { price });
    };
    v.getDrawings = () => this.myDrawings();
    v.addDrawing = (d) => { d.id = this.drawSeq++; this.myDrawings().push(d); this.redraw(); };
    v.removeDrawing = (id) => { const l = this.myDrawings(); const i = l.findIndex((d) => d.id === id); if (i >= 0) l.splice(i, 1); this.redraw(); };
    v.onDrawingsChanged = () => this.redraw();
    v.onCrosshair = (t, p) => { for (const o of this.views) if (o !== v) o.showCrosshair(t, p); };
    this.loadView(v);
    return v;
  }

  loadView(v: ChartView) {
    const r = this.raw;
    // 5 and 15-min: the days before today (5-min history) and then today's 1-min bars, so they span several days
    const multi = (sec: number) => {
      const today = aggregateBars(r.b1m, sec);
      const first = today.length ? today[0].time : Infinity;
      return aggregateBars(r.m5.filter((b) => b.time < first), sec).concat(today);
    };
    const firstToday = r.b1m.length ? r.b1m[0].time : Infinity;
    const bars = v.tf === "5s" ? r.b5s : v.tf === "1m" ? r.p1m.filter((b) => b.time < firstToday).concat(r.b1m)
      : v.tf === "5m" || v.tf === "15m" ? multi(v.sec)
      : (() => { const today = aggregateBars(r.b1m, 86400); const first = today.length ? today[0].time : Infinity;
                 return r.d1.filter((b) => b.time < first).concat(today); })();
    v.setBars(bars);
    v.setVwap(r.vwap);
    if (bars.length) {
      // every timeframe: fill the chart with as much history as fits with candles about 4 px apart
      const fit = Math.max(40, Math.floor((v.el.clientWidth - 70) / 4));
      v.chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, bars.length - fit), to: bars.length + 4 } as any);
    }
  }

  setPanelTf(i: number, tf: TF) {
    if (this.panelTf[i] === tf) return;
    this.panelTf[i] = tf;
    const old = this.views[i];
    old.destroy();
    this.views[i] = this.makeView(old.el, tf, i);
    this.markTabs();
    if (this.snap) this.render(this.snap);
  }

  markTabs() {
    document.querySelectorAll<HTMLElement>(".tabs").forEach((bar) => {
      const i = Number(bar.dataset.p);
      bar.querySelectorAll<HTMLButtonElement>("button[data-tf]").forEach((b) => b.classList.toggle("on", b.dataset.tf === this.panelTf[i]));
      bar.querySelector('[data-tog="fp"]')?.classList.toggle("on", this.panelFp[i]);
      bar.querySelector('[data-tog="profile"]')?.classList.toggle("on", this.panelProfile[i]);
      bar.querySelector('[data-tog="pat"]')?.classList.toggle("on", this.panelPat[i]);
      bar.querySelector(".restore")?.classList.toggle("hidden", this.hiddenPanel === null);
      bar.querySelector(".pclose")?.classList.toggle("hidden", this.hiddenPanel !== null);
    });
  }

  /** Charts one above the other (true) or side by side; remembered between sessions. */
  setStacked(on: boolean) {
    document.getElementById("main")!.classList.toggle("stack", on);
    const b = document.querySelector<HTMLButtonElement>(".tabs .layout");
    if (b) b.textContent = on ? "⇆ Side by side" : "⇅ Stack";
    try { localStorage.setItem("ta.stack", on ? "1" : "0"); } catch { /* storage off */ }
    for (const v of this.views) v.ovDirty = true;
  }

  /** Close one chart so the other gets its width; null shows both again. */
  hidePanel(i: number | null) {
    this.hiddenPanel = i;
    document.querySelectorAll<HTMLElement>(".tabs").forEach((bar) => {
      bar.parentElement!.classList.toggle("hidden", Number(bar.dataset.p) === i);
    });
    document.getElementById("main")!.classList.toggle("one", i !== null);
    this.markTabs();
    for (const v of this.views) v.ovDirty = true;
  }

  myDrawings(): Drawing[] {
    if (!this.drawings.has(this.symbol)) this.drawings.set(this.symbol, []);
    return this.drawings.get(this.symbol)!;
  }

  redraw() { for (const v of this.views) v.renderDrawings(); }

  bookMode: "ladder" | "book" = "ladder";
  printSizes: number[] = [];
  lastBook: [any, any[], any[]] = [null, [], []];

  renderBook(book: any, tape: any[], vap: any[] = []) {
    const el = document.getElementById("l2")!;
    const head = document.getElementById("l2head")!;
    // the button is made once: rebuilding it on every book update swallowed clicks
    let modeBtn = head.querySelector<HTMLButtonElement>("#l2mode");
    if (!modeBtn) {
      head.innerHTML = `Level 2 <button class="mini" id="l2mode" title="Switch between the price ladder and the venue list"></button>`;
      modeBtn = head.querySelector<HTMLButtonElement>("#l2mode")!;
      modeBtn.addEventListener("click", () => {
        modeBtn!.blur();
        this.bookMode = this.bookMode === "ladder" ? "book" : "ladder";
        try { localStorage.setItem("ta.ladder", this.bookMode === "ladder" ? "1" : "0"); } catch { /* storage off */ }
        this.renderBook(this.lastBook[0], this.lastBook[1], this.lastBook[2]);
      });
    }
    this.lastBook = [book, tape, vap];
    const label = this.bookMode === "ladder" ? "Venue list" : "Ladder";
    if (modeBtn.textContent !== label) modeBtn.textContent = label;
    document.querySelector(".book")!.classList.toggle("ladder", this.bookMode === "ladder");
    const n2 = (x: number) => x.toFixed(2);
    const sz = (z: number) => (z >= 1000 ? `${(z / 100).toFixed(0)}` : `${(z / 100).toFixed(z % 100 ? 1 : 0)}`);
    if (!book) {
      el.innerHTML = `<div class="muted l2none">No Level 2 for this ticker. In Paper it needs an IBKR depth subscription (e.g. NASDAQ TotalView-OpenView + its EDS add-on).</div>`;
    } else if (this.bookMode === "ladder") {
      // thinkorswim-style ladder: every cent from the deepest bid to the deepest ask, sizes summed over venues,
      // large orders (5x the median size on the book) highlighted, today's volume traded at each price
      const bid = new Map<number, number>(), ask = new Map<number, number>(), vol = new Map<number, [number, number]>();
      const key = (p: number) => Math.round(p * 100);
      for (const [p, z] of book.bids) bid.set(key(p), (bid.get(key(p)) ?? 0) + z);
      for (const [p, z] of book.asks) ask.set(key(p), (ask.get(key(p)) ?? 0) + z);
      for (const [p, b, sl] of vap) vol.set(key(p), [b, sl]);
      const sizes = [...bid.values(), ...ask.values()].sort((a, b) => a - b);
      const med = sizes.length ? sizes[Math.floor(sizes.length / 2)] : 0;
      const keys = [...bid.keys(), ...ask.keys()];
      if (!keys.length) { el.innerHTML = `<div class="muted l2none">Book is empty</div>`; }
      else {
        const lo = Math.min(...keys), hi = Math.max(...keys), last = this.snap?.market?.last != null ? key(this.snap.market.last) : null;
        const maxV = Math.max(1, ...[...vol.values()].map((v) => v[0] + v[1]));
        let rows = "";
        for (let k = hi; k >= lo && hi - k < 400; k--) {
          const b = bid.get(k), a = ask.get(k), v = vol.get(k);
          const big = (z?: number) => (z && med && z >= 5 * med ? " big" : "");
          const vw = v ? Math.round(((v[0] + v[1]) / maxV) * 100) : 0;
          rows += `<div class="lrow${k === last ? " last" : ""}"><span class="lb${big(b)}">${b ? sz(b) : ""}</span><span class="lp">${n2(k / 100)}</span><span class="la${big(a)}">${a ? sz(a) : ""}</span>` +
            `<span class="lv" title="${v ? `today at ${n2(k / 100)}: bought ${v[0]} / sold ${v[1]}` : ""}"><i style="width:${vw}%"></i></span></div>`;
        }
        const prev = el.querySelector<HTMLElement>(".lbody")?.scrollTop;
        el.innerHTML = `<div class="lhead"><span>Bid(00)</span><span>Price</span><span>Ask(00)</span><span>Vol</span></div><div class="lbody">${rows}</div>`;
        const lastRow = el.querySelector<HTMLElement>(".lrow.last") ?? el.querySelector<HTMLElement>(".lrow");
        const body = el.querySelector<HTMLElement>(".lbody")!;
        // keep where you scrolled; re-centre only when the last price has left the visible rows
        if (prev !== undefined) body.scrollTop = prev;
        if (lastRow && (prev === undefined || lastRow.offsetTop - body.offsetTop < body.scrollTop || lastRow.offsetTop - body.offsetTop > body.scrollTop + body.clientHeight - 14)) {
          body.scrollTop = lastRow.offsetTop - body.offsetTop - body.clientHeight / 2;
        }
      }
    } else {
      const maxZ = Math.max(1, ...book.bids.map((b: any) => b[1]), ...book.asks.map((a: any) => a[1]));
      const row = (side: string, [p, z, v]: [number, number, string]) =>
        `<div class="l2row ${side}"><i style="width:${Math.round((z / maxZ) * 100)}%"></i><span>${n2(p)}</span><span>${sz(z)}</span><span class="muted">${esc(v ?? "")}</span></div>`;
      el.innerHTML = `<div class="l2head"><span>Price</span><span>Size(00)</span><span>Venue</span></div>` +
        book.asks.slice(0, 10).reverse().map((a: any) => row("ask", a)).join("") +
        `<div class="l2spread">spread ${book.asks[0] && book.bids[0] ? n2(book.asks[0][0] - book.bids[0][0]) : "—"}</div>` +
        book.bids.slice(0, 10).map((b: any) => row("bid", b)).join("");
    }
    // time & sales: large single prints (10x the ticker's median print and $10k+) stand out
    for (const [, , z] of tape) this.printSizes.push(z);
    if (this.printSizes.length > 3000) this.printSizes.splice(0, this.printSizes.length - 3000);
    const sorted = this.printSizes.slice(-1500).sort((a, b) => a - b);
    const medP = sorted.length ? sorted[Math.floor(sorted.length / 2)] : 0;
    const ts = document.getElementById("tape")!;
    ts.innerHTML = tape.slice().reverse().map(([t, p, z, side]: [number, number, number, string]) => {
      const big = medP && z >= 10 * medP && z * p >= 10000;
      return `<div class="tp ${side}${big ? " bigprint" : ""}" ${big ? `title="large print: $${kfmt(z * p)}"` : ""}><span>${new Date(t * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour12: false })}</span><span>${p.toFixed(2)}</span><span>${big ? `$${kfmt(z * p)}` : z}</span></div>`;
    }).join("");
  }

  // ------------------------------------------------------------ saved scans (trader request 2026-12-21)
  scanDefs: any[] = [];
  scanMeta: any = { kinds: {}, fields: {} };
  scanSel = "";                                   // "" = live movers table
  scanDay: string | null = null;                  // null = today
  scanTimer: number | undefined;

  async loadScans(keep?: string) {
    const r = await this.request("scans");
    if (!r.ok) { setTimeout(() => this.loadScans(keep), 3000); return; }
    this.scanDefs = r.scans; this.scanMeta = { kinds: r.kinds, fields: r.fields };
    if (keep !== undefined) this.scanSel = keep;
    else { try { this.scanSel = localStorage.getItem("ta.scan") ?? ""; } catch { this.scanSel = ""; } }
    if (this.scanSel && !this.scanDefs.some((d) => d.id === this.scanSel)) this.scanSel = "";
    this.renderScanBar();
    this.showScan();
  }

  renderScanBar() {
    const bar = document.getElementById("scanbar")!;
    const opts = [`<option value="">Live: movers the app is watching now</option>`]
      .concat(this.scanDefs.map((d) => `<option value="${esc(d.id)}" ${d.id === this.scanSel ? "selected" : ""}>${esc(d.name)}</option>`));
    bar.innerHTML = `<select id="scansel" title="Pick a saved scan">${opts.join("")}</select>` +
      `<button class="mini" id="scancrit" title="See and change what this scan looks for">Criteria</button>` +
      `<button class="mini" id="scanrun" title="Scan again now">Run</button>` +
      `<button class="mini" id="scannew" title="Save a new scan">+ New</button>`;
    const sel = bar.querySelector<HTMLSelectElement>("#scansel")!;
    sel.onchange = () => {
      this.scanSel = sel.value; this.scanDay = null; sel.blur();
      try { localStorage.setItem("ta.scan", this.scanSel); } catch { /* storage off */ }
      this.showScan();
    };
    bar.querySelector<HTMLButtonElement>("#scancrit")!.onclick = (e) => {
      (e.target as HTMLElement).blur();
      this.editScan(this.scanDefs.find((d) => d.id === this.scanSel) ?? this.scanDefs.find((d) => d.live));
    };
    bar.querySelector<HTMLButtonElement>("#scanrun")!.onclick = async (e) => {
      (e.target as HTMLElement).blur();
      const id = this.scanSel || this.scanDefs.find((d) => d.live)?.id;
      if (!id) return;
      const r = await this.request("scan_run", { scan_id: id });
      this.toast(r.ok ? r.info : r.error, r.ok ? "info" : "warn");
      if (this.scanSel) setTimeout(() => this.refreshScan(), 1500);
    };
    bar.querySelector<HTMLButtonElement>("#scannew")!.onclick = (e) => {
      (e.target as HTMLElement).blur();
      this.editScan({ name: "", kind: "open_close", min_pct: 0.2, min_price: 0, max_price: 0, min_volume: 0, min_dollar_volume: 0, after_close: true });
    };
  }

  showScan() {
    const live = !this.scanSel;
    document.getElementById("movers")!.classList.toggle("hidden", !live);
    document.getElementById("scanres")!.classList.toggle("hidden", live);
    clearInterval(this.scanTimer);
    if (!live) { this.refreshScan(); this.scanTimer = window.setInterval(() => this.refreshScan(), 15000); }
  }

  async refreshScan() {
    if (!this.scanSel) return;
    const r = await this.request("scan_state", { scan_id: this.scanSel, day: this.scanDay });
    const el = document.getElementById("scanres")!;
    if (!r.ok) { el.innerHTML = `<div class="muted">${esc(r.error)}</div>`; return; }
    const def = this.scanDefs.find((d) => d.id === this.scanSel) ?? {};
    const pct = (x: number | null | undefined) => (x == null ? "—" : `${x >= 0 ? "+" : ""}${(x * 100).toFixed(0)}%`);
    const metricName = def.kind === "day_high" ? "Up at high" : def.kind === "open_close" ? "Open→close" : "Up now";
    const at = r.ran_at ? new Date(r.ran_at * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "numeric", minute: "2-digit" }) : null;
    const days = [r.today, ...r.days.filter((d: string) => d !== r.today)];
    const daySel = `<select id="scanday" title="Results kept by day">${days.map((d: string) => `<option value="${d}" ${d === (this.scanDay ?? r.today) ? "selected" : ""}>${d === r.today ? "Today" : d}</option>`).join("")}</select>`;
    const head = `<div class="loghead scanhead"><span>${r.running ? "scanning…" : at ? `ran ${at} ET · ${r.rows.length} found of ${r.candidates} checked` : "not run yet"}</span>${daySel}</div>` +
      (r.error ? `<div class="scanerr" title="${esc(r.error)}">scan error: ${esc(r.error)}</div>` : "");
    const rows = r.rows.map((x: any) => `<tr class="mrow ${x.symbol === this.symbol ? "sel" : ""}" data-sym="${esc(x.symbol)}"><td>${esc(x.symbol)}${x.delayed ? ' <span class="muted" title="15-minute delayed price">d</span>' : ""}</td>` +
      `<td>${x.last?.toFixed(2) ?? "—"}</td><td class="up">${pct(x.metric)}</td>${def.kind !== "now" ? `<td>${pct(x.pct_now)}</td>` : ""}${def.kind !== "day_high" ? `<td>${pct(x.pct_high)}</td>` : ""}` +
      `<td>${x.volume != null ? kfmt(x.volume) : "—"}</td><td>$${kfmt(x.dollar_volume || 0)}</td></tr>`).join("");
    el.innerHTML = head + (r.rows.length
      ? `<div class="scanwrap"><table><tr><th>Ticker</th><th>Last</th><th>${metricName}</th>${def.kind !== "now" ? "<th>Up now</th>" : ""}${def.kind !== "day_high" ? "<th>Max up</th>" : ""}<th>Vol</th><th>$ Vol</th></tr>${rows}</table></div>`
      : r.error ? "" : `<div class="muted">Nothing met this scan ${this.scanDay ? "that day" : "yet today"}.</div>`);
    el.querySelectorAll<HTMLElement>(".mrow").forEach((tr) => (tr.onclick = () => this.focus(tr.dataset.sym!)));
    const ds = el.querySelector<HTMLSelectElement>("#scanday")!;
    ds.onchange = () => { this.scanDay = ds.value === r.today ? null : ds.value; ds.blur(); this.refreshScan(); };
  }

  editScan(def: any) {
    if (!def) return;
    const box = document.getElementById("scanedit")!;
    const f = this.scanMeta.fields as Record<string, [string, string]>;
    const kinds = this.scanMeta.kinds as Record<string, string>;
    const fieldRow = (k: string) => {
      if (k === "watch_pct" && !def.live) return "";
      const [label, t] = f[k];
      const v = def[k];
      if (t === "bool") return `<label class="chk"><input type="checkbox" data-k="${k}" ${v !== false ? "checked" : ""}> ${esc(label)}</label>`;
      const shown = t === "pct" ? +((v ?? 0) * 100).toFixed(2) : (v ?? 0);
      return `<label>${esc(label)}${t === "num" ? " <span class=\"muted\">(0 = no limit)</span>" : ""}<input type="number" step="any" min="0" data-k="${k}" data-t="${t}" value="${shown}"></label>`;
    };
    box.innerHTML = `<div class="se-card"><div class="se-title">${def.id ? "Scan criteria" : "New scan"}</div>` +
      `<label>Name<input type="text" data-k="name" maxlength="90" value="${esc(def.name ?? "")}"></label>` +
      `<label>Looks for<select data-k="kind" ${def.live ? "disabled" : ""}>${Object.entries(kinds).map(([k, v]) => `<option value="${k}" ${k === def.kind ? "selected" : ""}>${esc(v)}</option>`).join("")}</select></label>` +
      Object.keys(f).map(fieldRow).join("") +
      (def.live ? `<div class="muted se-note">This is the scan behind the live movers table and mover alerts: changing its % also changes when the app calls a stock a mover.</div>` : "") +
      `<div class="muted se-note">Candidates: IBKR's top gainers, gainers since the open, hot by volume, most active, after-hours gainers and opening gaps, plus every mover the app recorded today${"" /* alpaca note added by engine when keys exist */}.</div>` +
      `<div class="se-btns"><button id="se-save">Save and run</button>${def.id && !def.live ? `<button id="se-del" class="warnbtn">Delete</button>` : ""}<button id="se-cancel">Cancel</button></div></div>`;
    box.classList.remove("hidden");
    const close = () => { box.classList.add("hidden"); box.innerHTML = ""; };
    box.querySelector<HTMLButtonElement>("#se-cancel")!.onclick = close;
    box.querySelector<HTMLButtonElement>("#se-del")?.addEventListener("click", async () => {
      const r = await this.request("scan_delete", { scan_id: def.id });
      this.toast(r.ok ? r.info : r.error, r.ok ? "info" : "warn");
      if (r.ok) { close(); this.loadScans(""); }
    });
    box.querySelector<HTMLButtonElement>("#se-save")!.onclick = async () => {
      const out: any = { id: def.id };
      box.querySelectorAll<HTMLInputElement>("[data-k]").forEach((inp) => {
        const k = inp.dataset.k!;
        if (inp.type === "checkbox") out[k] = inp.checked;
        else if (inp.type === "number") out[k] = inp.dataset.t === "pct" ? Number(inp.value) / 100 : Number(inp.value);
        else if (!(inp as any).disabled) out[k] = inp.value;
      });
      if (def.live) out.kind = def.kind;
      const r = await this.request("scan_save", { scan: out });
      if (!r.ok) { this.toast(r.error, "warn"); return; }
      this.toast(r.info, "info");
      close();
      await this.loadScans(r.scan.live ? this.scanSel : r.scan.id);
      try { localStorage.setItem("ta.scan", this.scanSel); } catch { /* storage off */ }
      setTimeout(() => this.refreshScan(), 2500);
    };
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
    const out: [string, number][] = s.orders.filter((o: any) => o.role === "stop" && o.stop != null).map((o: any) => [`ord:${o.id}`, o.stop]);
    if (s.position.target != null) out.push(["target", s.position.target]);
    return out;
  }

  autoLevel(): number | null {
    const pv = this.snap?.previews;
    if (pv?.short?.auto) return pv.short.level;
    if (pv?.long?.auto) return pv.long.level;
    return null;
  }

  onChartClick(p: { price?: number; bar?: Bar; ctrl: boolean; shift: boolean }) {
    const last = this.snap?.market?.last;
    if (this.armMode === "trigger" && p.price !== undefined && !p.shift) {
      // T, then click: the trigger. Ctrl+click snaps it to that candle's high or low.
      const px = p.ctrl && p.bar && last != null ? (p.bar.high > last ? p.bar.high : p.bar.low) : Math.round(p.price * 100) / 100;
      this.pendingTrigger = px;
      this.armMode = "entry";
      if (this.snap) this.render(this.snap);
      this.toast(`Trigger ${px.toFixed(2)}. Now set the risk level (click or Q/W/E/Z/X/C), then press the entry key`, "info");
      return;
    }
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
      v.patterns = s.patterns?.signals || [];
      v.fpSigs = s.patterns?.fp_signals || [];
      v.line("hod", m.hod, "#e0e0e0", "HOD", LineStyle.Dashed);
      v.line("lod", m.lod, "#e0e0e0", "LOD", LineStyle.Dashed);
      v.line("pmh", m.pm_high, "#8bc34a", "PM high", LineStyle.Dotted);
      v.line("pml", m.pm_low, "#8bc34a", "PM low", LineStyle.Dotted);
      v.line("ahh", m.ah_high, "#ffb74d", "AH high", LineStyle.Dotted);
      v.line("ahl", m.ah_low, "#ffb74d", "AH low", LineStyle.Dotted);
      const br = this.currentBandRisk(s);
      const rTag = (edge: number | undefined) => {
        if (!br || edge == null) return "";
        if (Math.abs(edge - br.loss_band) < 1e-9) return ` · ${br.loss_band_r?.toFixed(1)}R${br.stop_beyond_band ? " ⚠ before stop" : ""}`;
        if (Math.abs(edge - br.gain_band) < 1e-9 && br.gain_band_r != null) return ` · +${br.gain_band_r.toFixed(1)}R`;
        return "";
      };
      v.line("luld_up", s.halt?.upper, "#ff1744", `halt ${s.halt?.label ?? ""}${rTag(s.halt?.upper)}`, LineStyle.Dashed, 2);
      v.line("luld_dn", s.halt?.lower, "#ff1744", `halt ${s.halt?.label ?? ""}${rTag(s.halt?.lower)}`, LineStyle.Dashed, 2);
      (m.reversion || []).forEach(([pct, price]: [number, number], i: number) =>
        v.line(`rev${i}`, price, REV_COLORS[i % REV_COLORS.length], `-${Math.round(pct * 100)}% ${m.reversion_from ?? ""}`, LineStyle.SparseDotted));
      const pos = s.position;
      const keep = new Set<string>();
      if (pos) {
        v.line("avg", pos.avg, "#9e9e9e", `avg ${pos.side}`, LineStyle.Solid);
        for (const [k, price] of Object.entries(pos.r_lines || {})) { v.line(`R:${k}`, price as number, k === "2.5R" ? "#ffb74d" : "#4fc3f7", k, LineStyle.LargeDashed); keep.add(`R:${k}`); }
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
          for (const [k, price] of Object.entries(pv.r_lines)) { v.line(`pre:${k}`, price as number, k === "2.5R" ? "#ffb74d" : "#4fc3f7", `${k} (${pv.shares} sh)`, LineStyle.Dotted); pk.add(`pre:${k}`); }
          if (pv.auto) v.line("level", pv.level, "#ff5252", "auto risk level", LineStyle.Solid, 2);
        }
        v.clearLines("pre:", pk);
      }
      const ck = new Set<string>();
      for (const c of s.conditionals || []) {
        if (c.state !== "armed") continue;
        const name = `cond:${c.id}`;
        ck.add(name);
        v.line(name, c.trigger, "#e040fb", `T ${c.side} ${c.direction} ${c.trigger.toFixed(2)}${c.level != null ? ` · risk ${c.level.toFixed(2)}` : ""}`, LineStyle.Dashed, 2);
      }
      if (this.pendingTrigger != null) { v.line("cond:new", this.pendingTrigger, "#e040fb", "trigger (press entry key)", LineStyle.Dotted, 2); ck.add("cond:new"); }
      v.clearLines("cond:", ck);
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
        <span class="pctup ${m.pct_up == null ? "" : m.pct_up >= 0 ? "up" : "down"}" title="vs previous close">${m.pct_up == null ? "prev close ?" : `${m.pct_up >= 0 ? "+" : ""}${(m.pct_up * 100).toFixed(1)}%`}</span>${pnl}<button id="sessbtn" class="mini" title="This session's trades on ${m.symbol}">Trades</button><button id="jbtn" class="mini" title="Open the journal window">Journal</button></div>
      ${s.halted ? `<div class="haltnow">HALTED: ${s.halted}</div>` : ls ? `<div class="haltnow">LIMIT ${ls.side.toUpperCase()} ${ls.secs}s: a 5-minute pause follows at 15s</div>` : ""}
      ${this.sharesBox(s)}
      <div class="quote"><span>Last <b>${f2(m.last)}</b></span><span>Bid <b>${f2(m.bid)}</b></span><span>Ask <b>${f2(m.ask)}</b></span><span>Spread <b>${f2(spread)}</b></span></div>
      <div class="row">${s.halt ? `Halt band <b class="band">${f2(s.halt.lower)} – ${f2(s.halt.upper)}</b> (${s.halt.label})` : "No halt band this session"}${s.tight_band ? ' <span class="tight">closed &gt; $3: tight band</span>' : ""}</div>
      ${this.bandRiskRow(s)}
      ${this.borrowRow(s)}
      ${this.signalsRow(s)}
      ${this.patternsRow(s)}
      ${this.intelRows(s)}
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

  /** The trade's band on the losing side: how far in R, and whether a halt there could jump the stop. */
  currentBandRisk(s: Snapshot): any {
    if (s.position) return s.position.band_risk;
    const m = s.market, pv = s.previews || {};
    const side = s.trader_level != null ? (s.trader_level < (m.ask ?? m.last) ? "long" : "short") : pv.short?.auto ? "short" : pv.long?.auto ? "long" : null;
    return side ? pv[side]?.band_risk : null;
  }

  bandRiskRow(s: Snapshot): string {
    const b = this.currentBandRisk(s);
    if (!b) return "";
    const r = (x: number | null | undefined) => (x == null ? "—" : `${x.toFixed(1)}R`);
    const loss = `${b.loss_band.toFixed(2)} is ${b.loss_band_dist.toFixed(2)} (${r(b.loss_band_r)}) from price`;
    if (b.stop_beyond_band) {
      return `<div class="row"><b class="warn">HALT RISK</b>: band ${loss}, before your stop. A halt there can reopen past the stop: about <b class="down">${r(b.gap_loss_r)}</b> at a ${(b.gap_pct * 100).toFixed(0)}% gap${b.note ? ` · ${b.note}` : ""}</div>`;
    }
    return `<div class="row muted">Loss-side band ${loss} · stop is inside it · profit-side band ${b.gain_band.toFixed(2)} (${r(b.gain_band_r)})</div>`;
  }

  /** Short borrow: shares available, IBKR fee and what a night would cost. */
  borrowRow(s: Snapshot): string {
    const b = s.intel?.borrow;
    if (!b) return "";
    const k = (n: number | null | undefined) => (n == null ? "—" : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(0)}k` : `${n}`);
    const fee = b.fee_rate == null ? "fee —" : `fee <b class="${b.fee_rate >= 50 ? "down" : b.fee_rate >= 10 ? "warn" : ""}">${b.fee_rate.toFixed(1)}%/yr</b>`;
    const night = b.fee_rate != null && b.price ? ` · ≈$${(Math.ceil(100 * b.price * 1.02) * b.fee_rate / 100 / 360).toFixed(2)}/night per 100 sh` : "";
    const age = b.secs_since_change?.shortable_shares != null ? ` · avail. changed ${Math.round(b.secs_since_change.shortable_shares / 60)}m ago` : "";
    return `<div class="row sig muted">${b.demo ? "DEMO " : ""}Borrow ${k(b.shortable_shares)} sh${b.available != null ? ` (IBKR file ${k(b.available)})` : ""} · ${fee}${night}${age}</div>`;
  }

  /** Catalyst, SEC dilution and filings, and how comparable past movers did (SPEC §11). */
  intelRows(s: Snapshot): string {
    const i = s.intel;
    if (!i) return "";
    const esc = (t: string) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]!));
    const pc = (x: number | null | undefined) => (x == null ? "—" : `${Math.round(x * 100)}%`);
    const d = i.dilution;
    const dil = d ? `<span class="${d.score >= 50 ? "down" : d.score >= 25 ? "warn" : ""}" title="${esc(d.summary)}">dilution ${d.score} (${d.confidence})</span>`
      : `<span class="muted" title="SEC EDGAR">dilution ${i.sec === "on" ? "…" : "off"}</span>`;
    const fl = (i.filings || []).slice(0, 2).map((f: any) => `<span title="${esc(f.url)}">${esc(f.form)} ${esc((f.filed || "").slice(5))}</span>`).join(", ");
    const news = (i.news || []).map((h: string) => esc(h)).join("\n");
    let out = `<div class="row sig"><span title="${news}">${esc(i.catalyst ?? "catalyst —")}</span> · ${dil}${fl ? ` · ${fl}` : ""}</div>`;
    const sc = i.score;
    if (sc && sc.n > 0) {
      const p = sc.probabilities || {}, b = sc.base_rates || {};
      const drv = (sc.drivers || []).map((x: any) => `${x.criterion}: ${x.label} ${pc(x.rate)} vs ${pc(x.base)}`).join("\n");
      out += `<div class="row sig muted" title="${esc(drv)}">${s.intel.demo ? "DEMO history · " : ""}past movers N=${sc.n} (${sc.confidence}${sc.small_sample ? ", small sample" : ""}):
        fade 30% off HOD <b>${pc(p.fade_hod_30)}</b> (${pc(b.fade_hod_30)}) · +25% over PM high <b>${pc(p.cont_pm_25)}</b> (${pc(b.cont_pm_25)}) · red close <b>${pc(p.day_fade)}</b></div>`;
    } else if (sc) {
      out += `<div class="row sig muted">past movers: none labelled yet (recording builds this up)</div>`;
    }
    if ((i.macro || []).length) out += `<div class="row sig muted">macro: ${esc(i.macro.join(", "))}</div>`;
    return out;
  }

  /** Patterns on the last bars with their measured odds (never assumed): "not enough data" until recorded. */
  patternsRow(s: Snapshot): string {
    const p = s.patterns;
    if (!p) return "";
    const pc = (x: number | null | undefined) => (x == null ? "—" : `${Math.round(x * 100)}%`);
    const sig = (p.signals || []).slice(-3).reverse().map((g: any) => {
      const st = g.stats || {};
      const fl = g.flow > 0 ? "flow agrees" : g.flow < 0 ? "flow against" : "flow neutral";
      const odds = !st.n ? "no record yet" : !st.enough ? `not enough data (N=${st.n}/${p.min_n}, ${st.days}/${p.min_days} ticker-days)`
        : `${pc(st.rate)} vs ${pc(st.base)} normal (N=${st.n} on ${st.days} ticker-days, 95% ${pc(st.ci?.[0])}–${pc(st.ci?.[1])})${st.edge ? " <b>edge</b>" : " no proven edge"}`;
      return `<span class="${g.dir > 0 ? "up" : "down"}" title="${esc(g.label)} · ${fl} · odds of +1 ATR before −1 ATR">${g.dir > 0 ? "▲" : "▼"} ${esc(g.label)} <small>${esc(g.tf)}</small></span> <span class="muted">${fl} · ${odds}</span>`;
    });
    const lean = p.lean > 0 ? '<b class="up">lean UP</b>' : p.lean < 0 ? '<b class="down">lean DOWN</b>' : '<span class="muted">no measured lean</span>';
    return `<div class="row sig">${p.demo ? '<span class="muted">DEMO (random prices, not counted) · </span>' : ""}Patterns: ${lean}${sig.length ? " · " + sig.join(" · ") : ' <span class="muted">none on the last bars</span>'}</div>`;
  }

  /** Short setup and order flow at a glance (SPEC §2, §5.3, §9). */
  signalsRow(s: Snapshot): string {
    const g = s.signals;
    if (!g) return "";
    const k = (n: number | null | undefined) => (n == null ? "—" : Math.abs(n) >= 1000 ? `${(n / 1000).toFixed(1)}k` : `${n}`);
    const sgn = (n: number | null | undefined) => (n == null ? "" : n > 0 ? "up" : n < 0 ? "down" : "");
    const fl = g.flow || {};
    const test = g.hod_test === "retest" ? `retest ${g.retest_high?.toFixed(2) ?? ""}` : g.hod_test === "wait_pullback" ? "no pullback yet"
      : g.hod_test === "pulled" ? "pulled back" : g.hod_test === "failed" ? "FAILED" : "—";
    const weak = g.weakness ? `<b class="down">weakness ✓</b>` : g.weakness_expired ? "weakness: window over"
      : g.sell_share != null ? `sell ${(g.sell_share * 100).toFixed(0)}% (${g.weak_trades} tr)` : "weakness —";
    const run = s.run ? ` · run day ${s.run.day} ${s.run.run_pct >= 0 ? "+" : ""}${(s.run.run_pct * 100).toFixed(0)}%${s.run.warning ? ` <b class="warn">${s.run.warning}</b>` : ""}` : "";
    return `<div class="row sig"><b class="${g.side === "back" ? "up" : "warn"}">${g.side === "back" ? "BACK side" : "FRONT side"}</b> · HOD test ${test}
      · ${g.parabolic ? `<b class="warn" title="${g.parabolic}">parabolic</b>` : "not parabolic"} · ${weak}${g.tbt ? "" : ' · <b class="warn">no tick-by-tick</b>'}</div>
      <div class="row sig muted">Δ1m <b class="${sgn(fl.delta_1m)}">${k(fl.delta_1m)}</b> · Δ5m <b class="${sgn(fl.delta_5m)}">${k(fl.delta_5m)}</b> · cumΔ <b class="${sgn(fl.cum_delta)}">${k(fl.cum_delta)}</b>${fl.absorption ? ` · ${fl.absorption}` : ""}${fl.poc != null ? ` · POC ${fl.poc.toFixed(2)}` : ""}${run}</div>`;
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

  renderMovers(rows: any[], sc?: any) {
    const el = document.getElementById("movers")!;
    const pct = (x: number | null) => (x == null ? "—" : `${(x * 100).toFixed(0)}%`);
    const at = sc?.last_ok ? new Date(sc.last_ok * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour12: false }) : null;
    const lv = this.scanDefs.find((d) => d.live);
    const watch = Math.round((lv?.watch_pct ?? 0.15) * 100);
    const head = `<div class="loghead">Scanner · movers up ${watch}%+ · ${esc(sc?.source || "starting")}${at ? ` · scanned ${at} ET (${sc.candidates} found)` : " · no scan yet"}</div>` +
      (sc?.error ? `<div class="scanerr" title="${esc(sc.error)}">scanner error: ${esc(sc.error)}</div>` : "");
    if (!rows.length) {
      const html = `${head}<div class="muted">No tickers up ${watch}%+ yet. Click one here to chart it once they appear.</div>`;
      if (el.dataset.html !== html) { el.dataset.html = html; el.innerHTML = html; }
      return;
    }
    el.dataset.html = "";
    el.innerHTML = head + `<table><tr><th>Ticker</th><th>Last</th><th>Up</th><th>Max</th><th>Halt band</th><th>Last signal</th></tr>${
      rows.slice(0, 6).map((r) => `<tr class="mrow ${r.mover ? "" : "muted"} ${r.symbol === this.symbol ? "sel" : ""}" data-sym="${r.symbol}"><td>${r.symbol}${r.traded ? " ●" : ""}${r.tight_band ? ' <span class="tight" title="Closed above $3 yesterday: tight 10% halt band">10%</span>' : ""}</td>
        <td>${r.last?.toFixed(2) ?? "—"}</td><td>${pct(r.pct)}</td><td>${pct(r.max_pct)}</td>
        <td>${r.band ? `${r.band[0].toFixed(2)}–${r.band[1].toFixed(2)} (${r.band[2]})` : "none now"}</td>
        <td>${esc(r.last_signal.replace(/_/g, " "))}</td></tr>`).join("")}</table>`;
    el.querySelectorAll<HTMLElement>(".mrow").forEach((tr) => (tr.onclick = () => this.focus(tr.dataset.sym!)));
  }

  /** This session's trades on the ticker: entries 1, 2 (adds 1+1), exits 1a, 1b, ... */
  renderSessionTrades(m: any) {
    const box = document.getElementById("sesstrades")!;
    const t = (ts: number) => new Date(ts * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour12: false });
    const n = (x: any) => Number(x).toFixed(2);
    const rows = (m.trades || []).map((tr: any) => {
      const lines = [...tr.entries.map((e: any) => ({ ...e, kind: "in" })), ...tr.exits.map((x: any) => ({ ...x, kind: "out" }))]
        .sort((a: any, b: any) => a.ts - b.ts)
        .map((x: any) => `<tr class="${x.kind}"><td><b>${x.label}</b></td><td>${t(x.ts)}</td><td>${x.action === "BUY" ? "buy" : "sell"} ${x.qty}</td><td>@ ${n(x.price)}</td></tr>`).join("");
      const net = tr.net == null ? `<span class="muted">open</span>` : `<b class="${Number(tr.net) >= 0 ? "up" : "down"}">${Number(tr.net) >= 0 ? "+" : "−"}$${Math.abs(Number(tr.net)).toFixed(2)}</b>`;
      return `<tr class="hdr"><td colspan="4"><b style="color:${tradeColor(tr.n)}">● Trade ${tr.n}</b> · ${tr.side}${tr.setup && tr.setup !== tr.side ? ` · ${esc(tr.setup)}` : ""} · ${net}</td></tr>${lines}`;
    }).join("");
    box.innerHTML = `<div class="sthead">${esc(m.symbol)} trades ${m.day} <span class="muted">long ○ in ● out · short △▽ in ▲ out</span><button id="sessclose" class="mini" title="Close">✕</button></div>` +
      (rows ? `<table>${rows}</table>` : `<div class="muted">No trades on ${esc(m.symbol)} this session</div>`);
    // over the top of the right-hand column, never a chart; it starts under the ticker, position and quote rows
    const side = document.querySelector<HTMLElement>(".side")?.getBoundingClientRect();
    const quote = document.querySelector<HTMLElement>("#hud .quote")?.getBoundingClientRect();
    if (side) {
      box.style.left = `${side.left}px`; box.style.width = `${side.width}px`;
      box.style.top = `${quote ? quote.bottom + 2 : side.top}px`;
    }
    box.classList.remove("hidden");
    this.setSessMarkers(tradeMarkers(m.trades || []));
    if (!this.sessTimer) this.sessTimer = window.setInterval(() => this.send("session_trades"), 4000);
  }

  setSessMarkers(list: Marker[]) {
    this.sessMarkers = list;
    for (const v of this.views) { v.markers = list; v.ovDirty = true; }
  }

  closeSessionTrades() {
    document.getElementById("sesstrades")!.classList.add("hidden");
    if (this.sessTimer) { clearInterval(this.sessTimer); this.sessTimer = 0; }
    this.setSessMarkers([]);
  }

  // ---------------------------------------------------------------- the day's trade pictures for the journal
  /** Draw a ticker's day off screen with every trade circled; save the whole day (0) and one zoomed on each trade. */
  async captureDay(sym: string) {
    const r = await this.request("chart_data", { symbol: sym });
    if (!r.ok || !r.bars?.length || !r.trades?.length) return;
    const host = document.getElementById("offscreen")!;
    const el = document.createElement("div");
    el.style.cssText = "width:1400px;height:720px;position:relative;background:#101418";
    host.appendChild(el);
    const v = new ChartView(el, "1m", sym, () => {});
    try {
      v.setBars(r.bars);
      v.markers = tradeMarkers(r.trades);
      const tick = () => new Promise((res) => requestAnimationFrame(() => requestAnimationFrame(res)));
      v.chart.timeScale().fitContent();
      await tick(); v.drawOverlays();
      this.send("day_shot", { symbol: sym, day: r.day, n: 0, png: v.composeShot(1400) });
      for (const tr of r.trades) {
        const times = [...tr.entries, ...tr.exits].map((x: any) => x.ts);
        const a = ct(Math.min(...times) - 20 * 60), b = ct(Math.max(...times) + 20 * 60);
        v.chart.timeScale().setVisibleRange({ from: a, to: b } as any);
        await tick(); v.drawOverlays();
        this.send("day_shot", { symbol: sym, day: r.day, n: tr.n, png: v.composeShot(1400) });
      }
    } catch { /* not enough bars to draw */ }
    v.destroy();
    el.remove();
  }

  /** Every traded ticker's pictures at 16:05 and 20:05 ET (the end of regular hours and of after hours). */
  async dayShotClock() {
    const p = Object.fromEntries(etFmt.formatToParts(new Date()).map((x) => [x.type, x.value]));
    const hm = Number(p.hour) * 60 + Number(p.minute);
    const slot = hm >= 20 * 60 + 5 ? "ah" : hm >= 16 * 60 + 5 ? "reg" : null;
    const key = `${p.year}-${p.month}-${p.day}:${slot}`;
    if (!slot || this.shotSlots.has(key)) return;
    this.shotSlots.add(key);
    const r = await this.request("traded_today");
    for (const s of r.symbols || []) await this.captureDay(s);
  }

  /** A small picture of the 1-min chart for each closed trade (journal "Photo" column). */
  thumbTrades(trades: any[]) {
    for (const t of trades) {
      if (!t.trade_id || this.thumbed.has(t.trade_id)) continue;
      this.thumbed.add(t.trade_id);
      if (Date.now() / 1000 - t.ts > 120 || t.thumb) continue;          // only trades that just closed
      try {
        const v = this.views.find((x) => x.tf === "1m") ?? this.views[0];
        this.send("thumb", { trade_id: t.trade_id, png: v.composeShot(480) });
      } catch { /* no chart yet */ }
      setTimeout(() => this.captureDay(t.symbol), 3000);              // the day's pictures, updated after each trade
    }
  }

  renderTrades(trades: any[]) {
    this.thumbTrades(trades);
    const el = document.getElementById("trades")!;
    const n = (x: any) => (x == null ? "—" : Number(x).toFixed(2));
    el.innerHTML = trades.length ? trades.slice().reverse().map((t) => {
      const net = Number(t.net ?? t.realized);
      // slippage: fills vs the price when each order was sent, in cents per share and $ for the whole trade
      const sl = t.slip_total == null ? null : Number(t.slip_total), sh = Number(t.shares) || 0;
      const slip = sl == null ? "" : Math.abs(sl) < 0.005 ? " · slip 0" :
        ` · slip ${sl > 0 ? "−" : "+"}${sh ? `${(Math.abs(sl) / sh * 100).toFixed(1)}¢/sh ` : ""}($${Math.abs(sl).toFixed(2)})`;
      return `<div class="trade" title="slip = fills vs the price when each order was sent (stops: vs the stop price). It is not the trade's loss."><b>${t.symbol}</b> ${t.side} ${t.shares} · in ${n(t.avg)} → out ${n(t.exit_avg)} · <span class="${net >= 0 ? "up" : "down"}">${net >= 0 ? "+" : ""}${net.toFixed(2)}</span> <span class="muted">(costs ${n(t.costs)}${slip})</span></div>`;
    }).join("") : `<div class="muted">No closed trades yet</div>`;
  }

  renderAlerts(alerts: any[]) {
    const el = document.getElementById("alerts")!;
    const html = alerts.slice().reverse().map((a) =>
      `<div class="alert ${esc(a.level)}">${new Date(a.ts * 1000).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour12: false })} ${esc(a.symbol ?? "")} ${esc(a.text)}</div>`).join("");
    if (el.dataset.html !== html) { el.dataset.html = html; el.innerHTML = html; }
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

}

// On-screen keyboard: every hotkey drawn on its real key (US layout), coloured by kind.
// Each action on a key is also a button: clicking it does what the hotkey does (no confirmation).
type KeyDef = { kind: string; acts: [string, string, Action][] };   // [button label, hotkey hint, action]
const lvl = (k: "Q" | "W" | "E" | "Z" | "X" | "C" | "EN" | "CN"): Action => ({ kind: "level_key", key: k });
const KEYS: Record<string, KeyDef> = {
  Esc: { kind: "cancel", acts: [["Cancel", "Esc", { kind: "escape" }]] },
  F12: { kind: "nav", acts: [["Hide", "F12", { kind: "help" }]] },
  "`": { kind: "nav", acts: [["Ticker", "`", { kind: "ticker_box" }]] },
  "1": { kind: "stop", acts: [["Stop 1R", "1", { kind: "stop", which: "1R" }], ["Tgt 1R", "Ctrl+1", { kind: "target", r: 1 }]] },
  "2": { kind: "stop", acts: [["Stop 2R", "2", { kind: "stop", which: "2R" }], ["Tgt 2R", "Ctrl+2", { kind: "target", r: 2 }]] },
  "3": { kind: "stop", acts: [["Stop 3R", "3", { kind: "stop", which: "3R" }], ["Tgt 3R", "Ctrl+3", { kind: "target", r: 3 }]] },
  "5": { kind: "stop", acts: [["Tgt 5R", "Shift+5", { kind: "target", r: 5 as any }]] },
  Q: { kind: "level", acts: [["Risk HOD", "Q", lvl("Q")]] },
  W: { kind: "level", acts: [["Risk PMH", "W", lvl("W")]] },
  E: { kind: "level", acts: [["Risk 1m H", "E", lvl("E")], ["Risk now H", "Shift+E", lvl("EN")]] },
  R: { kind: "exit", acts: [["Sell ½", "R", { kind: "exit_partial", fraction: 0.5 }], ["Sell ¼", "Shift+R", { kind: "exit_partial", fraction: 0.25 }], ["Close", "A+R", { kind: "exit_full" }]] },
  T: { kind: "entry", acts: [["Arm trigger", "T", { kind: "arm_trigger" }]] },
  A: { kind: "mod", acts: [] },
  S: { kind: "entry", acts: [["Short", "A+S", { kind: "enter", side: "short", big: false }], ["Big short", "Shift+S", { kind: "enter", side: "short", big: true }]] },
  D: { kind: "none", acts: [] },
  F: { kind: "entry", acts: [["Long", "A+F", { kind: "enter", side: "long", big: false }], ["Big long", "Shift+F", { kind: "enter", side: "long", big: true }], ["Flip", "Ctrl+F", { kind: "flip" }]] },
  G: { kind: "stop", acts: [["Slide stop", "G", { kind: "stop", which: "slide" }], ["Guard OK", "Shift+G", { kind: "guard_ack" }]] },
  Z: { kind: "level", acts: [["Risk LOD", "Z", lvl("Z")]] },
  X: { kind: "level", acts: [["Risk PML", "X", lvl("X")], ["PANIC", "Shift+X", { kind: "panic", all: false }], ["PANIC all", "Ctrl+Shift+X", { kind: "panic", all: true }]] },
  C: { kind: "level", acts: [["Risk 1m L", "C", lvl("C")], ["Risk now L", "Shift+C", lvl("CN")]] },
  V: { kind: "stop", acts: [["Tgt size", "V", { kind: "target_size" }], ["No 5R exit", "Shift+V", { kind: "auto_exit" }]] },
  B: { kind: "stop", acts: [["Stop BE", "B", { kind: "stop", which: "BE" }]] },
};
const ROWS: string[][] = [
  ["Esc", "`", "1", "2", "3", "5"],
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
      const cls = a.kind === "panic" ? " danger" : a.kind === "flip" ? " flip" : "";
      const short = hint.replace("Shift+", "⇧").replace("Ctrl+", "^");
      return `<button class="kbtn${cls}" data-ka="${KEY_ACTIONS.length - 1}" title="${label} (${hint})">${label}<i>${short}</i></button>`;
    }).join("");
    const note = k === "A" ? `<span>hold + S/F/R</span>` : "";
    return `<div class="key ${d.kind}"><b>${k}</b>${btns}${note}</div>`;
  }).join("")}</div>`).join("");
  return `<div class="kbhead"><b>Hotkeys</b> <span class="muted">click or press · ⇧ Shift · ^ Ctrl · A+ hold A · F12 hides · right-click chart: draw</span></div>${rows}`;
}

const kfmt = (x: number) => (x >= 1e6 ? `${(x / 1e6).toFixed(x >= 1e7 ? 0 : 1)}M` : x >= 1e3 ? `${(x / 1e3).toFixed(x >= 1e4 ? 0 : 1)}k` : `${Math.round(x)}`);
const esc = (t: any) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]!));

/** Circles for the session trades: entries filled, exits rings, one colour per trade. */
function tradeMarkers(trades: any[]): Marker[] {
  const out: Marker[] = [];
  for (const tr of trades) {
    const color = tradeColor(tr.n);
    const short = tr.side === "short";
    for (const e of tr.entries) out.push({ t: e.ts, price: Number(e.price), label: e.label, color, entry: true, short, buy: e.action === "BUY" });
    for (const x of tr.exits) out.push({ t: x.ts, price: Number(x.price), label: x.label, color, entry: false, short, buy: x.action === "BUY" });
  }
  return out;
}

function mergeBar(arr: Bar[], b: Bar | null) {
  if (!b) return;
  const last = arr[arr.length - 1];
  if (last && b.time < last.time) return;
  if (last && b.time === last.time) arr[arr.length - 1] = b;
  else arr.push(b);
}

function fmtSize(x: number) {
  return x >= 1 ? "100%" : x === 0.5 ? "1/2" : x === 0.25 ? "1/4" : String(x);
}

(window as any).taApp = new App();
