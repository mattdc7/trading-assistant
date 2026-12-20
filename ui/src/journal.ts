// Journal window (trader request 2026-12-20): monthly calendar, per-ticker day sheet, scanned-ticker log.
// Everything is filled from the engine's records; a few fields (x, strategy, monthly data/software cost,
// paid interest, borrow fees) are typed in here and saved with the journal.

type Msg = Record<string, any>;
const ws = new WebSocket("ws://127.0.0.1:8766/journal");
let seq = 0;
const waiting = new Map<number, (m: Msg) => void>();
const $ = (id: string) => document.getElementById(id)!;

function ask(cmd: string, extra: Msg = {}): Promise<Msg> {
  return new Promise((res) => {
    const id = ++seq;
    waiting.set(id, res);
    ws.send(JSON.stringify({ cmd, id, symbol: "_", ...extra }));
  });
}
ws.onmessage = (e) => {
  const m = JSON.parse(e.data);
  if (m.type === "result" && waiting.has(m.id)) { waiting.get(m.id)!(m); waiting.delete(m.id); }
};
ws.onopen = () => show(tab);
ws.onclose = () => { $("status").textContent = "engine not running: start the app, then reopen the journal"; };

const esc = (t: any) => String(t ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]!));
const money = (x: any) => (x == null || x === "" ? "" : `${Number(x) < 0 ? "−" : ""}$${Math.abs(Number(x)).toFixed(2)}`);
const num = (x: any, d = 2) => (x == null || x === "" ? "" : Number(x).toFixed(d));
const big = (x: any) => (x == null ? "" : Number(x) >= 1e6 ? `${(Number(x) / 1e6).toFixed(2)}M` : Number(x) >= 1e3 ? `${(Number(x) / 1e3).toFixed(0)}k` : String(x));
const cls = (x: any) => (x == null ? "" : Number(x) > 0 ? "up" : Number(x) < 0 ? "down" : "");

const now = new Date();
let year = now.getFullYear(), month = now.getMonth() + 1;
let day = new Date(now.toLocaleString("en-US", { timeZone: "America/New_York" })).toISOString().slice(0, 10);
let tab: "calendar" | "day" | "tickers" = "calendar";

document.querySelectorAll<HTMLButtonElement>("nav button[data-tab]").forEach((b) =>
  b.addEventListener("click", () => show(b.dataset.tab as any)));
$("prev").addEventListener("click", () => { if (tab === "calendar") { month--; if (month < 1) { month = 12; year--; } } else day = shift(day, -1); show(tab); });
$("next").addEventListener("click", () => { if (tab === "calendar") { month++; if (month > 12) { month = 1; year++; } } else day = shift(day, 1); show(tab); });
$("refresh").addEventListener("click", () => show(tab));

function shift(d: string, n: number): string {
  const t = new Date(d + "T12:00:00Z");
  t.setUTCDate(t.getUTCDate() + n);
  while (t.getUTCDay() === 0 || t.getUTCDay() === 6) t.setUTCDate(t.getUTCDate() + (n < 0 ? -1 : 1));
  return t.toISOString().slice(0, 10);
}

async function show(t: typeof tab) {
  tab = t;
  document.querySelectorAll("nav button[data-tab]").forEach((b) => b.classList.toggle("on", (b as HTMLElement).dataset.tab === t));
  if (t === "calendar") return showMonth();
  if (t === "day") return showDay();
  return showTickers();
}

// ---------------------------------------------------------------- calendar (photo 1)
async function showMonth() {
  const r = await ask("journal_month", { year, month });
  const m = r.month, T = m.totals, C = m.costs;
  const name = new Date(year, month - 1, 1).toLocaleString("en-US", { month: "long" });
  $("title").textContent = `${name} ${year}`;
  const head = `<tr><th class="corner">${year}<br><b>${name}</b></th><th>Monday</th><th>Tuesday</th><th>Wednesday</th><th>Thursday</th><th>Friday</th><th>P&amp;L</th></tr>`;
  const rows = m.weeks.map((w: any, i: number) => `
    <tr class="dates"><td></td>${w.days.map((d: any) => `<td class="${d.in_month ? "" : "out"}">${Number(d.date.slice(5, 7))}/${Number(d.date.slice(8))}</td>`).join("")}<td></td></tr>
    <tr><td class="lbl">week ${i + 1}<br><span class="muted"># symbols</span></td>${w.days.map((d: any) =>
      `<td class="day ${d.in_month ? "" : "out"}" data-day="${d.date}"><b class="${cls(d.net)}">${d.net == null ? "" : money(d.net)}</b><br><span class="muted">${d.symbols || ""}</span></td>`).join("")}
      <td class="wk ${cls(w.net)}">${money(w.net)}<br><span class="muted">${w.symbols || ""}</span></td></tr>`).join("");
  const stat = (l: string, v: string) => `<tr><td class="lbl">${l}</td><td>${v}</td></tr>`;
  const edit = (f: string, v: number) => `<input class="note" data-scope="month" data-key="${year}-${String(month).padStart(2, "0")}" data-field="${f}" value="${v || ""}" placeholder="0.00">`;
  $("body").innerHTML = `<div class="cal"><table class="grid">${head}${rows}</table>
    <div class="blocks">
      <table class="stats">${stat("total symbols", T.symbols)}${stat("total shares", T.shares)}${stat("average day", money(T.average_day))}
        ${stat("trades (W/L)", `${T.trades} (${T.wins}/${T.losses})`)}</table>
      <table class="stats">${stat("avg win", money(T.avg_win))}${stat("avg loss", money(T.avg_loss))}${stat("largest profit", money(T.largest_profit))}${stat("largest loss", money(T.largest_loss))}</table>
      <table class="stats">${stat("avg % gain", num(T.avg_pct_gain) + "%")}${stat("avg % loss", num(T.avg_pct_loss) + "%")}${stat("largest % gain", num(T.largest_pct_gain) + "%")}${stat("largest % loss", num(T.largest_pct_loss) + "%")}</table>
      <table class="stats">${stat("avg net gain", money(T.avg_net_gain))}${stat("avg net loss", money(T.avg_net_loss))}${stat("largest net gain", money(T.largest_net_gain))}${stat("largest net loss", money(T.largest_net_loss))}</table>
      <table class="stats costs">${stat("Gross P/L", `<b class="${cls(C.gross)}">${money(C.gross)}</b>`)}${stat("Locate fees", money(C.locate_fees))}${stat("Comm", money(C.comm))}
        ${stat("Borrows", edit("borrows", C.borrows))}${stat("SEC", money(C.sec))}${stat("FINRA", money(C.finra))}
        ${stat("Data/Software", edit("data_software", C.data_software))}${stat("Rebate ECN", money(C.rebate_ecn))}${stat("Paid interest", edit("paid_interest", C.paid_interest))}
        ${stat("<b>Net P/L</b>", `<b class="${cls(C.net)}">${money(C.net)}</b>`)}</table>
    </div><p class="muted">Net P/L = trades' net (commissions and fees already off) − borrows − data/software − paid interest. SEC and FINRA are worked out from the fills; commission is IBKR's reported total minus those. Click a day to open it.</p></div>`;
  document.querySelectorAll<HTMLElement>("td.day").forEach((td) => td.addEventListener("click", () => { day = td.dataset.day!; show("day"); }));
  wireNotes();
}

// ---------------------------------------------------------------- day sheet (photo 2)
const DAY_COLS: [string, string, (r: any) => string][] = [
  ["AS", "account", (r) => esc(r.account)], ["Side", "", (r) => esc(r.side)], ["Symbol", "", (r) => `<b>${esc(r.symbol)}</b>`],
  ["Trades", "", (r) => r.trades], ["Bought Shares", "", (r) => r.bought], ["B Avg. Price", "", (r) => num(r.b_avg, 4)],
  ["Sold Shares", "", (r) => r.sold], ["S Avg. Price", "", (r) => num(r.s_avg, 4)], ["Net Share", "", (r) => r.net_shares],
  ["Current Price", "", (r) => num(r.current)], ["Day-trade P&L", "", (r) => `<span class="${cls(r.day_pnl)}">${money(r.day_pnl)}</span>`],
  ["OverNight Position", "", (r) => r.overnight_pos || ""], ["OverNight AvgCost", "", (r) => num(r.overnight_avg, 4)],
  ["Yesterday Close", "", (r) => num(r.prev_close)], ["ECN", "est.", (r) => money(r.ecn)], ["SEC", "est.", (r) => money(r.sec)],
  ["FINRA", "est.", (r) => money(r.finra)], ["Comm", "", (r) => money(r.comm)], ["HTB", "", (r) => (r.htb == null ? "" : r.htb ? "yes" : "no")],
  ["HTB shares", "shortable", (r) => big(r.htb_shares)], ["Swing", "", (r) => (r.swing ? "yes" : "")],
  ["Realized", "", (r) => `<span class="${cls(r.realized)}">${money(r.realized)}</span>`],
  ["Unrealized", "", (r) => `<span class="${cls(r.unrealized)}">${money(r.unrealized)}</span>`],
  ["Price/ share", "costs per share", (r) => num(r.cost_per_share, 4)], ["Locate % quoted", "IBKR borrow fee %/yr", (r) => num(r.locate_pct)],
  ["close", "", (r) => num(r.close)], ["est overnight cost", "borrow, one night", (r) => money(r.est_overnight_cost)],
];

async function showDay() {
  const r = await ask("journal_day", { day });
  $("title").textContent = `Day ${day}`;
  const rows: any[] = r.rows || [];
  const tot = (k: string) => rows.reduce((a, x) => a + (Number(x[k]) || 0), 0);
  $("body").innerHTML = rows.length ? `<div class="scroll"><table class="sheet"><tr>${DAY_COLS.map(([h, t]) => `<th title="${t}">${h}</th>`).join("")}</tr>
    ${rows.map((x) => `<tr>${DAY_COLS.map(([, , f]) => `<td>${f(x)}</td>`).join("")}</tr>`).join("")}
    <tr class="tot"><td colspan="10">Totals</td><td class="${cls(tot("day_pnl"))}">${money(tot("day_pnl"))}</td><td colspan="3"></td><td>${money(tot("ecn"))}</td><td>${money(tot("sec"))}</td><td>${money(tot("finra"))}</td><td>${money(tot("comm"))}</td><td colspan="3"></td><td>${money(tot("realized"))}</td><td>${money(tot("unrealized"))}</td><td colspan="4"></td></tr></table></div>`
    : `<p class="muted">No fills on ${day}.</p>`;
}

// ---------------------------------------------------------------- scanned / traded tickers (photos 3 and 4)
const TK_COLS: [string, string, (r: any) => string][] = [
  ["Symbol", "", (r) => `<b>${esc(r.symbol)}</b>${r.traded ? "" : ' <span class="muted">scanned</span>'}`],
  ["En Date", "", (r) => esc(r.date)], ["En Time", "first trade, else first seen (ET)", (r) => esc(r.time)],
  ["Vol PM", "", (r) => big(r.vol_pm)], ["VOL AH", "", (r) => big(r.vol_ah)], ["Avg Vol", "30-day", (r) => big(r.avg_vol)],
  ["FF", "float: SEC shares outstanding used as the proxy", (r) => big(r.float)], ["ShO", "shares outstanding (SEC)", (r) => big(r.shares_out)],
  ["Broker", "", (r) => esc(r.broker)], ["x", "your entry", (r) => noteInput(r, "x")], ["L/S", "", (r) => esc(r.ls)],
  ["Strategy", "setup tag, editable", (r) => noteInput(r, "strategy")],
  ["High", "", (r) => num(r.high)], ["Low", "", (r) => num(r.low)], ["Comm/ 1", "per share", (r) => num(r.comm_per_share, 4)],
  ["Comm $", "", (r) => money(r.comm)], ["Qty Loc", "IBKR: no per-trade locates", (r) => r.qty_loc], ["Locate/ 1", "", (r) => num(r.locate_per_share, 4)],
  ["Locates $", "", (r) => money(r.locates)], ["ECN B", "", (r) => money(r.ecn_b)], ["ECN S", "", (r) => money(r.ecn_s)], ["ECN T", "", (r) => money(r.ecn_t)],
  ["Fees", "all commissions and fees", (r) => money(r.fees)], ["Gross P&L", "", (r) => `<span class="${cls(r.gross)}">${money(r.gross)}</span>`],
  ["Net P&L", "", (r) => `<span class="${cls(r.net)}">${money(r.net)}</span>`],
  ["Photo", "1-min chart when the trade closed", (r) => (r.photo || []).map((p: string) => `<img src="../${esc(p)}" title="${esc(p)}">`).join("")],
];

function noteInput(r: any, f: string): string {
  return `<input class="note" data-scope="ticker" data-key="${esc(r.date)}:${esc(r.symbol)}" data-field="${f}" value="${esc(r[f])}">`;
}

async function showTickers() {
  const r = await ask("ticker_log", { day });
  $("title").textContent = `Tickers ${day}`;
  const rows: any[] = r.rows || [];
  $("body").innerHTML = rows.length ? `<div class="scroll"><table class="sheet tk"><tr>${TK_COLS.map(([h, t]) => `<th title="${t}">${h}</th>`).join("")}</tr>
    ${rows.map((x) => `<tr class="${x.traded ? "" : "dim"}">${TK_COLS.map(([, , f]) => `<td>${f(x)}</td>`).join("")}</tr>`).join("")}</table></div>`
    : `<p class="muted">No tickers recorded on ${day}.</p>`;
  wireNotes();
}

function wireNotes() {
  document.querySelectorAll<HTMLInputElement>("input.note").forEach((i) => i.addEventListener("change", async () => {
    const r = await ask("journal_note", { scope: i.dataset.scope, key: i.dataset.key, field: i.dataset.field, value: i.value });
    $("status").textContent = r.ok ? "saved" : `not saved: ${r.error}`;
    if (tab === "calendar") showMonth();
  }));
}
