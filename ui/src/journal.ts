// Journal window (trader request 2026-12-20): monthly calendar, per-ticker day sheet, scanned-ticker log.
// Everything is filled from the engine's records. A few fields can be corrected or typed in here and are saved with
// the journal: setup (filled automatically from the day type), strategy, and the month's data/software cost,
// paid interest and borrow fees.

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
let tab: "calendar" | "day" | "tickers" | "growth" | "patterns" | "whatif" | "timing" | "pc" = "calendar";
const pct = (x: any) => (x == null || x === "" ? "" : `${Number(x) >= 0 ? "+" : ""}${(Number(x) * 100).toFixed(1)}%`);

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
  if (t === "growth") return showGrowth();
  if (t === "patterns") return showPatterns();
  if (t === "whatif") return showWhatIf();
  if (t === "timing") return showTiming();
  if (t === "pc") return showPC();
  return showTickers();
}

// win rate after costs, average R and break-even win rate: this month and all-time (trader request 2026-12-25)
function perfTable(p: any): string {
  if (!p) return "";
  const pc = (x: any) => (x == null ? "—" : `${Math.round(Number(x) * 100)}%`);
  const r = (x: any) => (x == null ? "—" : `${Number(x).toFixed(2)}R`);
  const wr = (q: any) => {
    if (q.win_rate == null) return "—";
    const be = q.breakeven_win_rate;
    const c = be == null ? "" : Number(q.win_rate) >= Number(be) ? "up" : "down";
    return `<b class="${c}">${pc(q.win_rate)}</b>`;
  };
  const row = (l: string, f: (q: any) => string) => `<tr><td class="lbl">${l}</td><td>${f(p.month)}</td><td>${f(p.all)}</td></tr>`;
  return `<table class="stats perf"><tr><td></td><th>month</th><th>all-time</th></tr>
    ${row("trades", (q) => String(q.trades))}
    ${row("win rate before costs", (q) => `${pc(q.win_rate_before_costs)} <span class="muted">(${q.wins_before_costs}/${q.losses_before_costs})</span>`)}
    ${row("win rate after costs", (q) => `${wr(q)} <span class="muted">(${q.wins}/${q.losses})</span>`)}
    ${row("break-even win rate", (q) => pc(q.breakeven_win_rate))}
    ${row("avg winner (net)", (q) => r(q.avg_win_r))}
    ${row("avg loser (net)", (q) => (q.avg_loss_r == null ? "—" : `−${Number(q.avg_loss_r).toFixed(2)}R`))}
    ${row("avg per trade (net)", (q) => r(q.expectancy_r))}
    ${row("same-day shorts", (q) => (q.same_day_shorts ? `${q.same_day_shorts} <span class="muted" title="borrow taken as $0: whether IBKR charges for a short closed the same day is unverified">(borrow unverified)</span>` : "0"))}</table>`;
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
      `<td class="day ${d.in_month ? "" : "out"} ${d.net == null ? "" : Number(d.net) >= 0 ? "gday" : "rday"}" data-day="${d.date}"><b class="${cls(d.net)}">${d.net == null ? "" : money(d.net)}</b><br>${d.symbols ? `<span class="nsym" data-tickers="${esc((d.tickers || []).join(", "))}">${d.symbols} ${d.symbols === 1 ? "ticker" : "tickers"}</span>` : ""}</td>`).join("")}
      <td class="wk ${cls(w.net)}">${money(w.net)}<br><span class="muted">${w.symbols || ""}</span></td></tr>`).join("");
  const stat = (l: string, v: string) => `<tr><td class="lbl">${l}</td><td>${v}</td></tr>`;
  const edit = (f: string, v: number) => `<input class="note" data-scope="month" data-key="${year}-${String(month).padStart(2, "0")}" data-field="${f}" value="${v || ""}" placeholder="0.00">`;
  $("body").innerHTML = `<div class="cal"><table class="grid">${head}${rows}</table>
    <div class="blocks">
      <table class="stats">${stat("total symbols", T.symbols)}${stat("total shares", T.shares)}${stat("average day", money(T.average_day))}
        ${stat("trades (W/L after costs)", `${T.trades} (${T.wins}/${T.losses})`)}</table>
      <table class="stats">${stat("avg win", money(T.avg_win))}${stat("avg loss", money(T.avg_loss))}${stat("largest profit", money(T.largest_profit))}${stat("largest loss", money(T.largest_loss))}</table>
      <table class="stats">${stat("avg % gain", num(T.avg_pct_gain) + "%")}${stat("avg % loss", num(T.avg_pct_loss) + "%")}${stat("largest % gain", num(T.largest_pct_gain) + "%")}${stat("largest % loss", num(T.largest_pct_loss) + "%")}</table>
      <table class="stats">${stat("avg net gain", money(T.avg_net_gain))}${stat("avg net loss", money(T.avg_net_loss))}${stat("largest net gain", money(T.largest_net_gain))}${stat("largest net loss", money(T.largest_net_loss))}</table>
      ${perfTable(m.perf)}
      <table class="stats costs">${stat("Gross P/L", `<b class="${cls(C.gross)}">${money(C.gross)}</b>`)}${stat("Locate fees", money(C.locate_fees))}${stat("Comm", money(C.comm))}
        ${stat("Borrows", `<span title="per short trade: estimates until IBKR's actual charge is typed on the day sheet">${money(C.borrows)}</span>`)}${stat("SEC", money(C.sec))}${stat("FINRA", money(C.finra))}
        ${stat("Data/Software", edit("data_software", C.data_software))}${stat("Rebate ECN", money(C.rebate_ecn))}${stat("Paid interest", edit("paid_interest", C.paid_interest))}
        ${stat("<b>Net P/L</b>", `<b class="${cls(C.net)}">${money(C.net)}</b>`)}</table>
    </div><p class="muted">Win rate counts a trade as a win only if it made money after commissions, fees, locates and borrow; green when it is at or above the break-even win rate your own average winner and loser need (avg loser R ÷ (avg winner R + avg loser R)). R = the trade's planned risk. Net P/L = trades' net (commissions, fees, locates and borrows already off) − data/software − paid interest. SEC and FINRA are worked out from the fills; commission is IBKR's reported total minus those. Click a day to open it.</p></div>`;
  document.querySelectorAll<HTMLElement>("td.day").forEach((td) => td.addEventListener("click", () => { day = td.dataset.day!; show("day"); }));
  const tip = $("tip");
  document.querySelectorAll<HTMLElement>(".nsym").forEach((n) => {
    n.addEventListener("mouseenter", () => {
      tip.textContent = n.dataset.tickers || "";
      const r = n.getBoundingClientRect();
      tip.style.left = `${r.left}px`; tip.style.top = `${r.bottom + 4}px`;
      tip.classList.remove("hidden");
    });
    n.addEventListener("mouseleave", () => tip.classList.add("hidden"));
  });
  wireNotes();
}

// ---------------------------------------------------------------- day sheet (photo 2)
// Left to right: which trade -> shares and prices -> P&L -> costs -> borrow -> pictures
const DAY_COLS: [string, string, (r: any) => string, string?][] = [
  ["Date", "", (r) => esc(r.date)], ["Symbol", "", (r) => `<b>${esc(r.symbol)}</b>`],
  ["Setup", "day type, filled automatically; type to correct (FGD, SGD, OEGD, OEGU, GnC, FRD)", (r) => setupInput(r)],
  ["Side", "", (r) => esc(r.side)], ["Trades", "", (r) => r.trades],
  ["Bought", "shares", (r) => r.bought], ["B Avg", "", (r) => num(r.b_avg, 4)],
  ["Sold", "shares", (r) => r.sold], ["S Avg", "", (r) => num(r.s_avg, 4)], ["Net Shares", "", (r) => r.net_shares],
  ["Prev Close", "", (r) => num(r.prev_close)], ["Close", "", (r) => num(r.close)], ["Current", "", (r) => num(r.current)],
  ["Gross P&L", "realized, before costs", (r) => `<span class="${cls(r.gross)}">${money(r.gross)}</span>`, "gross"],
  ["Comm", "IBKR commission (total − SEC − FINRA)", (r) => money(r.comm), "comm"],
  ["SEC", "est.", (r) => money(r.sec), "sec"], ["FINRA", "est.", (r) => money(r.finra), "finra"],
  ["ECN", "not split out by IBKR", (r) => money(r.ecn), "ecn"],
  ["Locate", "short locate fee for the day; type it if your broker charged one (IBKR: none)", (r) => (r.side === "short" ? costInput(r, "locate") : ""), "locate_cost"],
  ["Borrow", "short borrow: estimated per night held until you type IBKR's actual charge", (r) => (r.side === "short" ? `<span title="${esc(r.borrow_basis || "")}">${money(r.borrow)}${String(r.borrow_basis || "").includes("unverified") ? ' <span class="muted">?</span>' : ""}</span>` : ""), "borrow"],
  ["Borrow Actual", "IBKR's charge from the statement; replaces the estimate", (r) => (r.side === "short" ? costInput(r, "borrow_actual") : "")],
  ["Fees Total", "commission, fees, locate and borrow", (r) => money(r.fees_total), "fees_total"],
  ["Net P&L", "gross − all costs", (r) => `<b class="${cls(r.net)}">${money(r.net)}</b>`, "net"],
  ["Unrealized", "open shares at the current price", (r) => `<span class="${cls(r.unrealized)}">${money(r.unrealized)}</span>`, "unrealized"],
  ["Cost/ Share", "all costs per share traded", (r) => num(r.cost_per_share, 4)],
  ["Overnight Pos", "", (r) => r.overnight_pos || ""], ["Overnight Avg", "", (r) => num(r.overnight_avg, 4)],
  ["Swing", "", (r) => (r.swing ? "yes" : "")],
  ["HTB", "hard to borrow", (r) => (r.htb == null ? "" : r.htb ? "yes" : "no")], ["Shortable", "IBKR shortable shares", (r) => big(r.htb_shares)],
  ["Borrow %", "IBKR borrow fee %/yr", (r) => num(r.locate_pct)], ["Est Overnight Cost", "borrow, one night", (r) => money(r.est_overnight_cost), "est_overnight_cost"],
  ["Charts", "click: the day's chart with every trade circled, or one trade", (r) => shotLinks(r)],
];

function shotLinks(r: any): string {
  const sh = r.shots || {};
  const keys = Object.keys(sh).sort((a, b) => Number(a) - Number(b));
  if (!keys.length) return `<span class="muted" title="saved after each trade and at 16:05 / 20:05 ET">—</span>`;
  return keys.map((k) => `<a href="#" class="shot" data-src="../${esc(sh[k])}" data-title="${esc(r.symbol)} ${esc(r.date)} ${k === "0" ? "whole day" : `trade ${k}`}">${k === "0" ? "day" : k}</a>`).join(" ");
}

function costInput(r: any, f: string): string {
  return `<input class="note cost" data-scope="ticker" data-key="${esc(r.date)}:${esc(r.symbol)}" data-field="${f}" value="${esc(r[f] ?? "")}" placeholder="0.00">`;
}

function setupInput(r: any): string {
  return `<input class="note setup" list="setups" data-scope="ticker" data-key="${esc(r.date)}:${esc(r.symbol)}" data-field="setup" value="${esc(r.setup)}" placeholder="—">`;
}

async function showDay() {
  const r = await ask("journal_day", { day });
  $("title").textContent = `Day ${day}`;
  const rows: any[] = r.rows || [];
  const tot = (k: string) => rows.reduce((a, x) => a + (Number(x[k]) || 0), 0);
  const body = rows.length ? rows.map((x) => `<tr>${DAY_COLS.map(([, , f]) => `<td>${f(x)}</td>`).join("")}</tr>`).join("") +
    `<tr class="tot">${DAY_COLS.map(([h, , , k], i) => `<td>${i === 0 ? "Totals" : k ? `<span class="${cls(tot(k))}">${money(tot(k))}</span>` : ""}</td>`).join("")}</tr>`
    : `<tr><td colspan="${DAY_COLS.length}" class="muted left">No fills on ${day}.</td></tr>`;
  $("body").innerHTML = `<div class="scroll"><table class="sheet"><tr>${DAY_COLS.map(([h, t]) => `<th title="${t}">${h}</th>`).join("")}</tr>${body}</table></div>`;
  wireNotes();
  wireShots();
}

function wireShots() {
  document.querySelectorAll<HTMLAnchorElement>("a.shot").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault();
    ($("modalimg") as HTMLImageElement).src = a.dataset.src!;
    $("modaltitle").textContent = a.dataset.title || "";
    $("modal").classList.remove("hidden");
  }));
}
$("modal").addEventListener("click", () => $("modal").classList.add("hidden"));
window.addEventListener("keydown", (e) => { if (e.key === "Escape") $("modal").classList.add("hidden"); });

// ---------------------------------------------------------------- scanned / traded tickers (photos 3 and 4)
// In the order the day happens: who and when -> setup -> price story -> volume and float -> borrow -> costs and P&L
const TK_COLS: [string, string, (r: any) => string, string][] = [
  ["Date", "", (r) => esc(r.date), "Ticker"],
  ["Symbol", "", (r) => `<b>${esc(r.symbol)}</b>${r.traded ? "" : ' <span class="muted">scanned</span>'}`, "Ticker"],
  ["Seen", "first time the scanner logged it (ET)", (r) => esc(r.time_seen), "Ticker"],
  ["Entry", "first trade (ET)", (r) => esc(r.time_entry), "Ticker"],
  ["L/S", "", (r) => esc(r.ls), "Ticker"],
  ["Setup", "filled automatically from the day type (provisional until 4 PM); type to correct", (r) => setupInput(r), "Setup"],
  ["Auto", "every day type the app found", (r) => `${esc(r.setup_auto)}${r.setup_auto && r.setup_final === false ? ' <span class="muted">so far</span>' : ""}`, "Setup"],
  ["Green Days", "green closes in a row before today", (r) => r.green_streak ?? "", "Setup"],
  ["Strategy", "the entry's setup tag; type to change", (r) => noteInput(r, "strategy"), "Setup"],
  ["Prev Close", "", (r) => num(r.prev_close), "Pre-market"],
  ["PM High", "", (r) => num(r.pm_high), "Pre-market"], ["% at PM High", "PM high vs previous close", (r) => pctCell(r.pct_pm_high), "Pre-market"],
  ["Open", "9:30 open", (r) => num(r.open), "Regular hours"], ["% at Open", "the gap: open vs previous close", (r) => pctCell(r.pct_open), "Regular hours"],
  ["HOD", "", (r) => num(r.hod), "Regular hours"], ["HOD Time", "", (r) => esc(r.hod_time), "Regular hours"],
  ["% at HOD", "HOD vs previous close", (r) => pctCell(r.pct_hod), "Regular hours"],
  ["% Open→HOD", "", (r) => pctCell(r.pct_open_to_hod), "Regular hours"],
  ["Low after HOD", "", (r) => num(r.low_after_hod), "Regular hours"],
  ["% Down from HOD", "lowest price after HOD vs HOD", (r) => pctCell(r.pct_low_from_hod), "Regular hours"],
  ["LOD", "", (r) => num(r.lod), "Regular hours"],
  ["Close", "4:00 PM close", (r) => num(r.close), "Close"], ["% at Close", "close vs previous close", (r) => pctCell(r.pct_close), "Close"],
  ["% Close from HOD", "close vs HOD", (r) => pctCell(r.pct_close_from_high), "Close"],
  ["AH High", "", (r) => num(r.ah_high), "After hours"], ["% at AH High", "", (r) => pctCell(r.pct_ah_high), "After hours"],
  ["Max % Up", "highest % up the scanner saw", (r) => pctCell(r.pct_up_max), "After hours"],
  ["Vol PM", "", (r) => big(r.vol_pm), "Volume"], ["Vol Reg", "", (r) => big(r.vol_reg), "Volume"], ["Vol AH", "", (r) => big(r.vol_ah), "Volume"],
  ["Avg Vol", "30-day", (r) => big(r.avg_vol), "Volume"], ["Rel Vol", "(PM + regular) / 30-day average", (r) => num(r.rel_vol, 1), "Volume"],
  ["Float", "SEC shares outstanding used as the float", (r) => big(r.float), "Volume"], ["ShO", "shares outstanding (SEC)", (r) => big(r.shares_out), "Volume"],
  ["HTB", "", (r) => (r.htb == null ? "" : r.htb ? "yes" : "no"), "Borrow"], ["Shortable", "IBKR shortable shares", (r) => big(r.shortable_shares), "Borrow"],
  ["Borrow %", "IBKR fee %/yr", (r) => num(r.fee_rate), "Borrow"],
  ["Broker", "", (r) => esc(r.broker), "Trade"], ["Shares", "bought + sold", (r) => r.shares_traded ?? "", "Trade"],
  ["Comm/ 1", "per share", (r) => num(r.comm_per_share, 4), "Trade"], ["Comm $", "", (r) => money(r.comm), "Trade"],
  ["Qty Loc", "IBKR: no per-trade locates", (r) => r.qty_loc, "Trade"], ["Locate/ 1", "", (r) => num(r.locate_per_share, 4), "Trade"],
  ["Locates $", "", (r) => money(r.locates), "Trade"], ["ECN B", "", (r) => money(r.ecn_b), "Trade"], ["ECN S", "", (r) => money(r.ecn_s), "Trade"],
  ["ECN T", "", (r) => money(r.ecn_t), "Trade"], ["Fees", "all commissions and fees", (r) => money(r.fees), "Trade"],
  ["Gross P&L", "", (r) => `<span class="${cls(r.gross)}">${money(r.gross)}</span>`, "Trade"],
  ["Net P&L", "", (r) => `<b class="${cls(r.net)}">${money(r.net)}</b>`, "Trade"],
  ["Photo", "chart when each trade closed", (r) => (r.photo || []).map((p: string, i: number) => `<a href="#" class="shot" data-src="../${esc(p)}" data-title="${esc(r.symbol)} trade ${i + 1}"><img src="../${esc(p)}"></a>`).join(""), "Trade"],
];

function pctCell(x: any): string {
  return x == null ? "" : `<span class="${cls(x)}">${pct(x)}</span>`;
}

function noteInput(r: any, f: string): string {
  return `<input class="note" data-scope="ticker" data-key="${esc(r.date)}:${esc(r.symbol)}" data-field="${f}" value="${esc(r[f])}">`;
}

async function showTickers() {
  const r = await ask("ticker_log", { day });
  $("title").textContent = `Tickers ${day}`;
  const rows: any[] = r.rows || [];
  const groups: [string, number][] = [];
  for (const c of TK_COLS) {
    if (groups.length && groups[groups.length - 1][0] === c[3]) groups[groups.length - 1][1]++;
    else groups.push([c[3], 1]);
  }
  const body = rows.length ? rows.map((x) => `<tr class="${x.traded ? "" : "dim"}">${TK_COLS.map(([, , f]) => `<td>${f(x)}</td>`).join("")}</tr>`).join("")
    : `<tr><td colspan="${TK_COLS.length}" class="muted left">No tickers recorded on ${day} yet: the scanner logs every ticker up 15%+ once a minute while the app runs.</td></tr>`;
  $("body").innerHTML = `<div class="scroll"><table class="sheet tk"><tr class="grp">${groups.map(([g, n]) => `<th colspan="${n}">${g}</th>`).join("")}</tr>
    <tr>${TK_COLS.map(([h, t]) => `<th title="${t}">${h}</th>`).join("")}</tr>${body}</table></div>`;
  wireNotes();
  wireShots();
}

// ---------------------------------------------------------------- pattern odds, as measured
// marked R vs R got, and what-if timing (trader request 2026-12-25)
async function showWhatIf() {
  const r = await ask("journal_whatif");
  $("title").textContent = "Timing what-ifs";
  const w = r.whatif;
  if (!w) { $("body").innerHTML = `<p class="muted">${esc(r.error || "not available")}</p>`; return; }
  const R = (x: any) => (x == null ? "—" : `${Number(x) >= 0 ? "+" : ""}${Number(x).toFixed(2)}R`);
  const P = (x: any) => (x == null ? "—" : `${Math.round(Number(x) * 100)}%`);
  const dP = (x: any) => (x == null ? "" : `<span class="${cls(x)}">${Number(x) >= 0 ? "+" : ""}${Math.round(Number(x) * 100)} pts</span>`);
  const dR = (x: any) => (x == null ? "" : `<span class="${cls(x)}">${R(x)}</span>`);
  const M = w.marked;
  const note = w.enough ? "" : `<p class="warnline">Not enough data yet: ${w.trades} of ${w.min_trades} closed trades. The numbers below will move a lot until then.</p>`;
  const group = (pre: string) => w.scenarios.filter((s: any) => s.name.startsWith(pre) && (pre !== "exit " || !s.name.startsWith("exit at")));
  const table = (title: string, rows: any[]) => `<h3>${title}</h3><table class="sheet whatif"><tr><th>If you had…</th><th>trades</th><th>win rate</th><th>vs actual</th><th>avg R</th><th>vs actual</th><th>missed</th></tr>${
    rows.map((s: any) => `<tr><td class="left">${esc(s.name)}</td><td>${s.trades}</td><td>${P(s.win_rate)}</td><td>${dP(s.d_win_rate)}</td><td>${R(s.avg_r)}</td><td>${dR(s.d_avg_r)}</td><td>${s.missed || ""}</td></tr>`).join("") ||
    `<tr><td colspan="7" class="muted left">No trades with saved price data yet.</td></tr>`}</table>`;
  const per = (w.per_trade || []).slice().reverse().map((t: any) => `<tr><td>${new Date(t.ts * 1000).toLocaleDateString("en-US", { timeZone: "America/New_York" })}</td><td><b>${esc(t.symbol)}</b></td><td>${esc(t.side || "")}</td><td>${R(t.marked_r)}</td><td><span class="${cls(t.actual_r)}">${R(t.actual_r)}</span></td><td>${R(t.best_before_r)}${t.gave_back_r > 0.05 ? ` <span class="down">(gave back ${Number(t.gave_back_r).toFixed(2)}R)</span>` : ""}</td><td>${R(t.best_after_r)}${t.left_r > 0.05 ? ` <span class="muted">(left ${Number(t.left_r).toFixed(2)}R)</span>` : ""}</td></tr>`).join("");
  $("body").innerHTML = `<div class="whatifwrap">${note}
    <table class="stats"><tr><td class="lbl">closed trades</td><td>${w.trades}</td></tr>
      <tr><td class="lbl">actual win rate (after costs)</td><td>${P(w.actual.win_rate)}</td></tr>
      <tr><td class="lbl">actual avg R (after costs)</td><td>${R(w.actual.avg_r)}</td></tr></table>
    <h3>Marked R vs R you got</h3>
    <table class="stats"><tr><td class="lbl">trades with a marked target</td><td>${M.trades}</td></tr>
      <tr><td class="lbl">avg marked R</td><td>${R(M.avg_marked_r)}</td></tr>
      <tr><td class="lbl">avg R you got on them</td><td>${R(M.avg_actual_r)}</td></tr>
      <tr><td class="lbl">avg shortfall</td><td>${R(M.avg_shortfall_r)}</td></tr>
      <tr><td class="lbl">price reached the marked target</td><td>${P(M.reached)}</td></tr></table>
    <h3>Your exits: better price before or after?</h3>
    <table class="stats"><tr><td class="lbl">avg profit given back (best before exit − what you got)</td><td>${R(w.gave_back_avg_r)}</td></tr>
      <tr><td class="lbl">avg left on the table (best in the hour after, before the stop)</td><td>${R(w.left_avg_r)}</td></tr>
      <tr><td class="lbl">trades where the better price came before your exit</td><td>${w.better_before ?? 0}</td></tr>
      <tr><td class="lbl">trades where it came after your exit</td><td>${w.better_after ?? 0}</td></tr></table>
    ${table("Exits: fixed targets (same entry and stop)", w.scenarios.filter((s: any) => s.name.startsWith("exit at")))}
    ${table("Exits: closing sooner or later (a later exit stops out if price hit the stop)", group("exit "))}
    ${table("Entries: getting in sooner or later (same exit and stop; R and size change)", group("enter "))}
    <p class="muted">Hindsight best, the furthest price went your way, averaged ${R(w.hindsight_best_avg_r)} after costs. That's only knowable afterwards, so it isn't a rule you could have followed. All figures are after commissions, fees, locates and borrow. The rules are applied to every trade alike, using the 1-minute bars saved around each trade.</p>
    <h3>Per trade</h3><table class="sheet"><tr><th>Date</th><th>Symbol</th><th>Side</th><th>Marked</th><th>Got</th><th>Best before your exit</th><th>Best in the hour after</th></tr>${per || `<tr><td colspan="7" class="muted left">No closed trades yet.</td></tr>`}</table></div>`;
}

// when movers make their low and high of day (trader request 2026-12-26)
async function showTiming() {
  const r = await ask("journal_timing");
  $("title").textContent = "Mover low/high times (ET)";
  const T = r.timing;
  if (!T) { $("body").innerHTML = `<p class="muted">${esc(r.info || r.error || "not available")}</p>`; return; }
  const d = (x: any) => (x.n ? `<b>${x.median}</b> <span class="muted">(middle half ${x.p25}–${x.p75}, n=${x.n})</span>` : "—");
  const pc = (x: any) => (x.n ? `<b>${x.median}%</b> <span class="muted">(middle half ${x.p25}–${x.p75}%, n=${x.n})</span>` : "—");
  const m = (x: any) => (x.n ? `<b>${x.median} min</b> <span class="muted">(middle half ${x.p25}–${x.p75}, n=${x.n})</span>` : "—");
  const dr = (x: any) => (x == null ? `<span class="muted">needs 10+ dates</span>` : `${x > 0 ? "+" : ""}${x} min per trading day ${x > 0 ? "(later)" : x < 0 ? "(earlier)" : ""}`);
  const note = T.enough ? "" : `<p class="warnline">Not enough data yet: ${T.days} of ${T.min_days} mover days. These will move a lot until then.</p>`;
  const byDate = T.by_date.slice().reverse().map((x: any) => `<tr><td>${x.day}</td><td>${x.n}</td><td>${x.low ?? ""}</td><td>${x.high ?? ""}</td><td>${x.low_first}/${x.n}</td></tr>`).join("");
  const rec = T.recent.slice().reverse().map((x: any) => `<tr><td>${x.day}</td><td><b>${esc(x.symbol)}</b></td><td>${x.low}</td><td>${x.high}</td><td>${x.low_first ? "low first" : "high first"}</td><td>${x.minutes}</td><td>${x.pct_up_low_to_high == null ? "" : `${(x.pct_up_low_to_high * 100).toFixed(0)}%`}</td></tr>`).join("");
  $("body").innerHTML = `<div class="whatifwrap">${note}
    <table class="stats">
      <tr><td class="lbl">mover days recorded</td><td>${T.days} over ${T.dates} dates</td></tr>
      <tr><td class="lbl">low of day, time</td><td>${d(T.low_time)}</td></tr>
      <tr><td class="lbl">high of day, time</td><td>${d(T.high_time)}</td></tr>
      <tr><td class="lbl">low came before the high</td><td>${T.low_first_share == null ? "—" : `${Math.round(T.low_first_share * 100)}% of days`}</td></tr>
      <tr><td class="lbl">on low-first days: low at</td><td>${d(T.low_first_low_time)}</td></tr>
      <tr><td class="lbl">on low-first days: high at</td><td>${d(T.low_first_high_time)}</td></tr>
      <tr><td class="lbl">low → high (low-first days)</td><td>${m(T.low_to_high_min)}</td></tr>
      <tr><td class="lbl">high → low (high-first days)</td><td>${m(T.high_to_low_min)}</td></tr>
      <tr><td class="lbl">drift of the low's time (last 20 dates)</td><td>${dr(T.drift_low_min_per_day)}</td></tr>
      <tr><td class="lbl">drift of the high's time (last 20 dates)</td><td>${dr(T.drift_high_min_per_day)}</td></tr></table>
    <h3>High of day → lowest point after it</h3>
    <table class="stats">
      <tr><td class="lbl">time from the high to that low</td><td>${m(T.hod_to_low.minutes)}</td></tr>
      <tr><td class="lbl">drop from the high</td><td>${pc(T.hod_to_low.pct)}</td></tr>
      <tr><td class="lbl">that low came at</td><td>${d(T.hod_to_low.time)}</td></tr></table>
    <h3>Smaller swings</h3>
    <p>A swing counts once price turns <input id="swingpct" type="number" min="0.5" max="50" step="0.5" value="${+(T.swings.min_pct * 100).toFixed(2)}" style="width:60px"> % from its last high or low <button id="swingset">Apply</button> <span class="muted">(remembered; recalculates every day already recorded)</span></p>
    <table class="stats">
      <tr><td class="lbl">swings per mover day</td><td>${m(T.swings.per_day).replace(" min", "")}</td></tr>
      <tr><td class="lbl">low → next high: time</td><td>${m(T.swings.up_minutes)}</td></tr>
      <tr><td class="lbl">low → next high: size</td><td>${pc(T.swings.up_pct)}</td></tr>
      <tr><td class="lbl">high → next low: time</td><td>${m(T.swings.down_minutes)}</td></tr>
      <tr><td class="lbl">high → next low: size</td><td>${pc(T.swings.down_pct)}</td></tr></table>
    <table class="sheet"><tr><th>Half hour (ET)</th><th>Swing lows</th><th>Swing highs</th></tr>${T.swings.by_half_hour.map((x: any) => `<tr><td>${x.time}</td><td>${x.lows}</td><td>${x.highs}</td></tr>`).join("") || `<tr><td colspan="3" class="muted left">Nothing collected yet.</td></tr>`}</table>
    <p class="muted">Regular hours (9:30–4:00 ET) of each stock the app recorded as a mover or the intraday scan found. Known only after the day is over, so this describes past days rather than calling a low live. Movers are picked because they ran, so this is about stocks that moved, not small caps in general.</p>
    <h3>By date (median time)</h3><table class="sheet"><tr><th>Date</th><th>Movers</th><th>Low</th><th>High</th><th>Low first</th></tr>${byDate || `<tr><td colspan="5" class="muted left">Nothing collected yet.</td></tr>`}</table>
    <h3>Each mover day</h3><table class="sheet"><tr><th>Date</th><th>Symbol</th><th>Low at</th><th>High at</th><th>Order</th><th>Minutes apart</th><th>Low → high</th></tr>${rec || `<tr><td colspan="7" class="muted left">Nothing collected yet.</td></tr>`}</table></div>`;
  $("swingset").addEventListener("click", async () => {
    const v = Number(($("swingpct") as HTMLInputElement).value);
    const res = await ask("journal_timing_set", { swing_pct: v / 100 });
    $("status").textContent = res.ok ? res.info : `not changed: ${res.error}`;
    if (res.ok) showTiming();
  });
}

async function showPatterns() {
  const r = await ask("pattern_stats");
  $("title").textContent = "Pattern odds";
  const st = r.stats;
  if (!st) { $("body").innerHTML = `<p class="muted">Pattern tracking is not running.</p>`; return; }
  const p = (x: any) => (x == null ? "" : `${(Number(x) * 100).toFixed(0)}%`);
  const fl = (k: string) => (k === "" ? "all" : k === "1" ? "flow agrees" : k === "-1" ? "flow against" : "flow neutral");
  const rows = Object.entries(st.patterns as Record<string, any>).sort((a, b) => b[1].n - a[1].n).map(([key, v]) => {
    const [name, tf, f] = key.split("|");
    const lab = r.labels[name] || [name, 0];
    return `<tr class="${v.enough ? "" : "dim"}"><td class="left ${lab[1] > 0 ? "up" : "down"}">${lab[1] > 0 ? "▲" : "▼"} ${esc(lab[0])}</td><td>${esc(tf)}</td><td class="left">${fl(f)}</td><td>${v.n}</td><td>${v.days}</td>
      <td>${v.enough ? p(v.rate) : "not enough data"}</td><td>${p(v.base)}</td><td>${v.enough ? `${p(v.ci[0])}–${p(v.ci[1])}` : ""}</td>
      <td>${v.enough ? p(v.held_out_rate) : ""}</td><td>${v.avg_r15_atr == null ? "" : num(v.avg_r15_atr)}</td><td>${v.edge ? "<b class=\"up\">yes</b>" : ""}</td></tr>`;
  }).join("");
  $("body").innerHTML = `${r.demo ? `<p class="warn">DEMO: random prices. These numbers are kept in memory only and never count.</p>` : ""}
    <p class="muted">Win = price moves 1 ATR (1-min) the signal's way before 1 ATR against, within 30 bars. Normal = the same for ordinary bars
    (1-min: up ${p(st.base["1m|1"])}, down ${p(st.base["1m|-1"])}). "Edge" needs ${r.min_n}+ records from ${r.min_days}+ ticker-days, a 95% lower bound
    above normal after correcting for the ${st.tried} pattern/flow combinations tried, and the latest 30% of records (held out) above normal too.</p>
    <div class="scroll"><table class="sheet"><tr><th>Pattern</th><th>Chart</th><th>Order flow</th><th>N</th><th title="different ticker + day pairs: signals on one ticker and day move together, so the range counts these">Ticker-days</th><th>Win rate</th><th>Normal</th><th>95% range</th><th>Held-out</th><th>Avg after 15 bars (ATR, after spread)</th><th>Edge</th></tr>
    ${rows || `<tr><td colspan="11" class="muted left">Nothing recorded yet: patterns are recorded on every watched ticker while the app runs.</td></tr>`}</table></div>`;
}

// ---------------------------------------------------------------- account growth
async function showGrowth() {
  const r = await ask("journal_growth");
  const g = r.growth;
  $("title").textContent = "Account growth";
  const pts: any[] = g.trades;
  const W = 1100, H = 320, P = 44;
  let chart = `<p class="muted">No closed trades yet. The line starts at the $${num(g.start)} virtual account.</p>`;
  if (pts.length) {
    const vals = [g.start, ...pts.map((p) => p.balance)];
    const lo = Math.min(...vals), hi = Math.max(...vals), span = hi - lo || 1;
    const x = (i: number) => P + (i / Math.max(1, vals.length - 1)) * (W - 2 * P);
    const y = (v: number) => H - P + 10 - ((v - lo) / span) * (H - 2 * P);
    const path = vals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
    const ticks = [lo, (lo + hi) / 2, hi].map((v) => `<text x="${P - 6}" y="${y(v) + 4}" text-anchor="end">$${v.toFixed(0)}</text><line x1="${P}" x2="${W - P}" y1="${y(v)}" y2="${y(v)}" class="gl"/>`).join("");
    let lastDay = "";
    const dayMarks = pts.map((p, i) => {
      if (p.day === lastDay) return "";
      lastDay = p.day;
      return `<line x1="${x(i + 1)}" x2="${x(i + 1)}" y1="${P - 10}" y2="${H - P + 10}" class="dl"/><text x="${x(i + 1) + 3}" y="${H - P + 24}">${p.day.slice(5)}</text>`;
    }).join("");
    const dots = pts.map((p, i) => `<circle cx="${x(i + 1)}" cy="${y(p.balance)}" r="3" class="${p.net >= 0 ? "w" : "l"}"><title>${esc(p.symbol)} ${p.day} ${money(p.net)} → ${money(p.balance)}</title></circle>`).join("");
    chart = `<svg class="growth" viewBox="0 0 ${W} ${H + 20}" width="${W}" height="${H + 20}">${ticks}${dayMarks}<line x1="${P}" x2="${W - P}" y1="${y(g.start)}" y2="${y(g.start)}" class="start"/><path d="${path}" class="eq"/>${dots}</svg>`;
  }
  // running sheet: each day's % of the principal it started with, the principal after it, and the day's amount
  let prin = Number(g.start);
  const days = `<tr><td></td><td></td><td>${num(prin)}</td><td></td><td></td></tr>` + (g.days || []).map((d: any) => {
    const p = prin ? Number(d.net) / prin : 0;
    prin += Number(d.net);
    return `<tr><td>${d.day}</td><td class="${cls(p)}">${p >= 0 ? "" : "−"}${Math.abs(p).toFixed(4)}</td><td>${num(prin)}</td><td class="${cls(d.net)}">${Number(d.net) < 0 ? "−" : ""}${Math.abs(Number(d.net)).toFixed(2)}</td><td class="muted">${d.trades}</td></tr>`;
  }).join("");
  $("body").innerHTML = `<div class="gstats"><span>Start <b>${money(g.start)}</b></span><span>Now <b class="${cls(g.balance - g.start)}">${money(g.balance)}</b></span>
    <span>Return <b class="${cls(g.return_pct)}">${g.return_pct == null ? "" : `${g.return_pct >= 0 ? "+" : ""}${g.return_pct.toFixed(1)}%`}</b></span>
    <span>Max drawdown <b class="down">${money(g.max_drawdown)}</b></span><span>Trades <b>${pts.length}</b></span></div>${chart}
    <table class="sheet small run"><tr><th>Date</th><th title="the day's net ÷ the principal at the start of the day">daily percent +/-</th><th>Principle</th><th>Daily amount</th><th>Trades</th></tr>${days}</table>
    <p class="muted">The virtual account the app trades with (starts at $${num(g.start)}), after every closed trade's net P&amp;L.</p>`;
}

function wireNotes() {
  document.querySelectorAll<HTMLInputElement>("input.note").forEach((i) => i.addEventListener("change", async () => {
    const r = await ask("journal_note", { scope: i.dataset.scope, key: i.dataset.key, field: i.dataset.field, value: i.value });
    $("status").textContent = r.ok ? "saved" : `not saved: ${r.error}`;
    if (tab === "calendar") showMonth();
    else if (i.classList.contains("cost") && r.ok) showDay();     // locate / borrow change the day's net
  }));
}

// read-only PC check, taken each time the engine starts (trader request 2026-12-26: will a backtester fit?)
async function showPC() {
  const r = await ask("pc_info");
  $("title").textContent = "This PC";
  const p = r.pc;
  if (!p) { $("body").innerHTML = `<p class="muted">No reading yet. It is taken each time the engine starts.</p>`; return; }
  const g = (x: any) => (x == null ? "unknown" : `${x} GB`);
  const drives = (p.drives || []).map((d: any) =>
    `<tr><td class="lbl">Drive ${esc(d.drive)}${d.app_here ? " (app is here)" : ""}</td><td>${d.free_gb} GB free of ${d.total_gb} GB</td></tr>`).join("");
  $("body").innerHTML = `<p class="muted">Checked ${esc(new Date(p.checked).toLocaleString())}. Read only, saved on this PC, not sent anywhere.</p>
    <table class="stats">
    <tr><td class="lbl">Memory (RAM)</td><td>${g(p.ram_total_gb)} total, ${g(p.ram_free_gb)} free at start</td></tr>
    <tr><td class="lbl">Processor</td><td>${esc(p.cpu)} (${p.cores} cores)</td></tr>
    ${drives}
    <tr><td class="lbl">System</td><td>${esc(p.os)}, Python ${esc(p.python)}</td></tr></table>`;
}
