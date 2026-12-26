# Trading Assistant

Built from [docs/SPEC.md](docs/SPEC.md) (v1.4). **Status: Phases 1, 3, 4 and 5 built and tested in simulation (Phase 2 partly: tranches still to do). Not yet verified against IBKR paper.**

The trader makes the calls (ticker, direction, risk level, timing). The app sizes the trade, places the
orders, protects the position, enforces the loss limits, and exits on command or by rule.

## Safety

- **Paper only.** `broker.mode` accepts `sim` or `ibkr_paper`. The IBKR adapter refuses to trade unless every
  account IBKR reports starts with `DU`/`DF` (paper). Going live is a deliberate code change after the
  go-live gate in SPEC §15, not a setting.
- **Order Safety Invariant (§6.1)** is enforced in one place (`engine/orders/ledger.py`): the engine never
  adds exit quantity while any request on that ticker is unconfirmed, and counts an unconfirmed modify at its
  larger size. A randomized test runs 300 interleavings of trader actions, price moves and broker timing and
  checks the broker's own state after every step: no position ever crosses zero and live exit quantity never
  exceeds shares held.
- **Fail closed.** Risk Engine unreachable or its state unreadable → no new entries. Broker disconnected →
  no new entries until it reconnects and reconciles. Stops stay at the broker throughout.

## Run it on Windows (double-click)

- `start-demo.bat`: fake prices, no IBKR. Safe to try anything.
- `start-paper.bat`: IBKR paper account. Start IB Gateway (IB API, Paper Trading) first.
- `update.bat`: get the latest version from GitHub.

Close the app by closing its window and the black console windows.

## Run it (command line)

```bash
pip install -r requirements.txt
python -m pytest                       # 371 tests (SPEC §15 acceptance tests that belong to Phase 1, plus more)

# Demo: simulated broker and synthetic prices, nothing reaches IBKR
python -m engine.main --demo
cd ui && npm install && npm start      # Electron window; or `npm run build` and open ui/index.html
```

IBKR paper (IB Gateway paper running, API on port 4002):

```bash
python -m engine.risk.service          # Risk Engine, its own process (SPEC §3, §14)
python -m verification.run connect     # then the SPEC §16 tests; see docs/verification.md
# set broker.mode: ibkr_paper in a config override, then:
python -m engine.main --config config/local.yaml --symbol F
```

## Layout

| Path | What |
|---|---|
| `config/default.yaml` | Every number in the spec, with the spec's default (§0.3) |
| `engine/risk/` | Risk Engine: sizing balance, loss counters, open-risk budget, lockouts, SQLite persistence, TCP service + fail-closed client |
| `engine/sizing.py` | Entry cap, share count, rejects, automatic stop near HOD/LOD (§4, §5.1a) |
| `engine/app.py` | Order manager, coverage ledger use, exit by modification (A/B), escalation, kill, targets, Position Guard, reconcile on restart/reconnect |
| `engine/broker/sim.py` | Simulated broker: top-of-book fills, double bid/ask stop trigger, partial fills, injected rejects, disconnects and races |
| `engine/broker/ibkr.py` | IBKR paper adapter (ib_async) |
| `engine/market/state.py` | Session highs/lows, reference high/low, VWAP re-anchored per session, 5-sec and 1-min bars |
| `verification/run.py` | SPEC §16 paper tests 0–7; results append to `docs/verification.md` |
| `ui/` | Electron shell, Lightweight Charts, hotkey router (debounce, no auto-repeat, A-chords) |

## Phase 1 scope (SPEC §15) and what's left

Done: Risk Engine, sizing, order manager, coverage ledger, Position Guard, simulated broker, IBKR paper adapter,
one ticker with 1-min and 5-sec charts, entry and close keys, the stop keys (B, 1/2/3, G, level keys,
Ctrl+click), partial exits, the default 2R target, Esc and Ctrl+X.

Not yet done:
- **Run on IBKR paper.** Nothing here has talked to IB Gateway; the §16 scripts are written but unrun.
- Exit fallback C (§6.5) and the 20:00 cancel of conditional entries (Phase 3).
- Paper-mode offer after a daily lockout (§3), dragging the stop line, timeframe switching.
- Phases 2–6.

## Movers and halt bands (added 2026-12-16, confirmed with the trader)

- `engine/movers.py`: every ticker up 15%+ is watched and recorded (5-sec and 1-min bars, signal log) whether
  or not it is traded; up 30%+ makes it a mover. Each signal's outcome at 1/5/15/30 minutes is stored
  (missed-opportunity log, `data/movers.sqlite`). Paper mode finds tickers with IBKR's top % gainers scanner.
- `engine/halts.py`: LULD bands from the prior close (Tier 2: 10% above $3, 20% from $0.75 to $3, lesser of
  $0.15/75% below $0.75; Tier 1 5% above $3; doubled 15:35-16:00 except Tier 2 above $3; overnight 20% with a
  $1/$3 minimum). When the stop (1R) is outside the live band on its side, the entry is allowed but shows and alerts a
  HALT RISK warning (trader's change 2026-12-17; it used to block). A warning fires
  if the band later moves inside an open position's stop; the stop itself is never moved for it.

## Trader changes to the spec (2026-12-16)

- The automatic target is **5R** (spec: 2R). Ctrl+1/2/3 still set a closer target if you choose to.
- Plain click on the chart sets the risk level before entry, and the level line can be dragged anywhere
  before entry. After entry, a stop moves tighter freely, and may move looser only to a level that is still
  at or past break-even (average entry), so the trade can never turn into a loss.
- Flip button: closes the position, then enters the other side at a new risk level once flat.
- Hovering a candle shows its high/low and how far the stop sits beyond it.
- The on-screen keyboard keys are buttons, and no on-screen button asks for confirmation (a single click
  sends an entry). Keyboard entries still need two keys.
- The side panel shows the shares held in the trade, updating as partial exits fill.

## Trader changes (2026-12-18)

- **$2,000 virtual account on Paper.** The $250k paper balance is never used for sizing. A virtual balance
  (config `account`) starts at $2,000 and moves with every closed trade and every commission/fee; limits,
  the sizing-balance steps and buying power (1x, no borrowing) all use it. It is kept in the risk state.
- **Costs.** Commissions (IBKR's reports in Paper; IBKR Pro Fixed-style in the demo) are charged to the trade
  and the balance. The trade log shows entry, average exit, costs and net. Loss counters still count closed
  trade results only (SPEC §3).
- **Halts (LULD Plan).** Reference price stands at least 30 s; the day's first reference is the opening print.
  Limit state (bid at the upper band / offer at the lower band) is shown; 15 s of it means a 5-minute pause.
  Paper trusts IBKR's halt status: entries are blocked and exits are not chased during a halt. The demo
  keeps prices inside the bands and pauses 5 minutes after 15 s at a band. Overnight bands only cap prices.
- **Stop cushion.** Q/W/E/Z/X/C, Shift+E/C, Ctrl+click and the auto level put the stop beyond the level by the
  spread, at least 2 cents. A level you click or drag stays exactly where you put it, and it now overrides
  the auto level (SPEC §5.1a no longer pulls a wider level back to HOD/LOD).
- **New keys.** Shift+E / Shift+C: risk at the current (forming) 1-minute candle's high / low. Shift+V: turn
  the 5R auto exit off (or back on) for the current trade.
- **Screen.** Right column fits a 1080p screen without scrolling (keys at the bottom), Bid/Ask/Spread are
  labeled, day P&L is hidden until clicked, VWAP shows its price, the 10-60% pullback lines each have their
  own colour, the candle readout is top-right, and right-click on a chart draws horizontal/trend lines or
  measures a move (price, %, bars, time).

## Trader changes (2026-12-18, second list)

- **Level 2 and time & sales** in a narrow column between the charts and the info column. Paper uses IBKR
  SMART depth for the focused ticker (needs depth subscriptions, e.g. NASDAQ TotalView-OpenView plus its EDS
  add-on for API use; IBKR allows 3 depth requests at a time on a small account). Hidden orders never show.
  Time & sales comes from the tick-by-tick trade feed (green at the ask, red at the bid). The demo
  simulates both.
- **Chart tabs** (5 sec, 1 min, 15 min, Daily) on each chart. 15 min is built from the 1-min bars; daily
  history comes from IBKR (1 year, regular hours) plus today's bar from the intraday bars.
- **Drawings** are shared by every chart of the ticker: trend lines (drag the line to move it, drag an end
  to change length/angle), horizontal lines (drag up/down), right-click a line to delete it. The measure
  box resizes from its bottom-left and top-right corners; its stats sit on top of the box.
- **Crosshair** follows the mouse on every chart at once.
- **Target line** can be dragged after entry.
- **Shortcuts on every button.** New: Ctrl+F starts a flip, Ctrl+5 target 5R, Ctrl+G acknowledges a
  guard alert.
- **Auto risk level fixes:** at a fresh high/low it is never closer than the minimum stop distance (it was
  being rejected), and after 4 pm it uses the after-hours high/low.

## Trader changes (2026-12-18, third list)

- Paper loads today's 1-minute history (extended hours) from IBKR when a ticker opens, so PM high/low,
  HOD/LOD, AH high/low and VWAP are right even if the app starts mid-day. The demo builds a full day from
  4:00 ET.
- Steady charts: only candles and the session levels size the price scale; R lines, the risk level and the
  target move over it without rescaling.
- The bottom button bar is gone: every action is on the clickable keyboard map (shortcut on each button,
  Flip in purple, PANIC all added). The horizontal crosshair shows on every chart even where that time
  isn't visible.
- Demo spread changes occasionally instead of on every print (the shares-allowed number sizes from the
  ask + 2 spreads, so spread jumps moved it a lot).
- The launchers download and install any new version from GitHub when the app starts. A banner shows when a
  newer version appears while the app is open; it never restarts itself mid-session.

## Decisions made where the spec was silent

1. **Minimum stop distance** is measured from the current bid/ask (the touch), not the entry cap. Stricter.
2. **Partial exit (§6.5)**: the new stop for the remaining shares is placed once the broker confirms the
   reduced exit order, not before. Placing it earlier can over-cover if the modify is rejected (rule 5:
   the invariant wins). The remaining shares are unprotected for one round trip, as the spec already accepts.
3. **Adding to an open position** (decided by M): the same entry key adds shares, but only while the
   position is smaller than the trade's risk amount allows at its *current* stop. The add's share count is
   capped so that, if the stop is hit, the loss on all shares (held plus added) stays within that trade's
   risk amount (normal or big, as the trade was opened). If the stop has been moved to break-even or into
   profit, the held shares risk $0, so the full risk amount is available again. R per share stays locked
   from the original entry; the average entry and target move with the add. Opposite-side entries are
   refused while a position is open.
4. **Position Guard, smaller than expected**: besides alerting and blocking entries, it shrinks the app's
   stops' share count to the broker's size (the stop price doesn't move) so a stop never sells more than is
   held, and entries stay blocked until the trader clicks "Seen guard alert: unblock entries".
5. **Guard confirmation**: a mismatch must persist for 2 checks and 1 second before the guard acts, so a fill
   that is still in flight isn't mistaken for an outside trade.
6. **Open risk** used in the budget checks includes entry orders still working (remaining shares ×
   |cap − stop|), so two quick entries on different tickers can't both spend the same budget.
7. **Kill** measures unrealized loss at the bid (long) or ask (short).
8. **On-screen entry buttons** originally asked for a confirmation click; the trader removed it on 2026-12-17.
9. **Position found after restart with no app stop**: the app does not invent a stop. It alerts and blocks
   entries; the first stop key or click places the stop.

### Drawing changes (2026-12-18, evening)
- Trend lines follow the mouse smoothly (no snapping to candles; prices round to the cent on release) and redraw live on every chart.
- Trend line ends can be dragged past the last candle; handles show on the ends when you hover the line.
- Right-click a trend line → "Extend line to the right" (or "Stop extending right").
- Measure stats sit below the box for a drop and above it for a rise.

## Phases 3, 4 and 5 (built 2026-12-19)

| Module | What it does |
|---|---|
| `engine/signals.py` | Failed HOD test state machine (front side / back side), parabolic 1-min candle, weakness after a new HOD |
| `engine/app.py` | Front-side short gate (§5.3, `gates.front_side_short: block / warn / off`), conditional entries (§5.4: T, click trigger, level, entry key; one-shot; expires with its position; none 20:00-4:00, all cancelled at 20:00; Esc disarms), full journal rows (setup tag, stop moves, slippage vs mid, R multiple, MFE/MAE, outcome) |
| `engine/slots.py` | Tick-by-tick slots: open positions, then the focused ticker, then the biggest movers (`data.tbt_slots`, [VERIFY]) |
| `engine/orderflow.py` | Trades classified against the quote: buy/sell volume, delta, cumulative delta, 1 s / 5 s / 1 min flow bars, per-second quote imbalance, volume at price, TPO, absorption |
| `engine/recorder.py` | Storage policy (§12): flow bars kept permanently; raw trades of traded/flagged tickers as gzip CSV for 90 days; borrow (shortable shares) changes; shares-outstanding snapshots; daily disk use; low-space warning; background batch writer |
| `engine/runs.py` | Multi-day runs: Day N, compounded run %, run high, drawdown, end rules, intraday 50% retrace warning |
| `engine/alpaca.py` | Alpaca history (next-day backfill of movers), news, fallback movers scanner. Keys from `APCA_API_KEY_ID` / `APCA_API_SECRET_KEY` only; off without them |
| `engine/macro.py` | Direction-change alerts: delta turning over 5/15/30 min, stair-steps on 1/5 min, VWAP and 9 EMA lost/reclaimed, failed HOD test, rallies on falling volume |
| `engine/catalyst.py` | Keyword catalyst classifier (spec categories) and sympathy keywords |
| `engine/sec.py` | SEC EDGAR: new-filing alerts (polled every `sec.poll_s`), shares outstanding, dilution risk score (offerings near market, ATM and its minimum price, in-the-money warrants/convertibles, equity lines and floors, shelf and baby-shelf, cash runway and going concern, deficiency notices, reverse splits, offering cadence), next-earnings estimate. Off until `sec.user_agent` (name + email) is set in `config/local.yaml` |
| `engine/scoring.py` | Outcome labels per mover day; nearest-neighbour comparison with past movers: percentiles, fade/continuation probabilities, N, confidence, drivers, small-sample flag |
| `engine/intel.py` | Ties these into the engine, signal log and HUD |

`config/local.yaml` (not committed) is now loaded automatically when it exists.
The demo's past-mover history is synthetic and marked "DEMO history" in the HUD.

## Borrow tracking, execution journal, halt-band risk (trader request 2026-12-19)

- **Borrow (`engine/borrow.py`):** once a ticker is up 15% (and for the focused ticker and open shorts), every 5 s
  the app records shortable shares (IBKR tick 89), the shortable level (tick 46) and IBKR's fee rate, rebate rate
  and available shares from its public short-stock file (ftp2.interactivebrokers.com, user `shortstock`, `usa.txt`,
  re-read every 5 minutes), with price, % up, distance from the high, VWAP extension, session and time of day
  (`borrow_samples` in `data/market.sqlite`). Every change is logged with the seconds since the previous change
  (`borrow_changes`), which measures how often IBKR really refreshes each value. `BorrowTracker.patterns()`
  summarises fee and availability by half-hour and by % up. IBKR has no per-trade locates (it charges a daily
  fee on shorts held overnight); the `locate_price` column is there for a locate broker later.
- **Execution journal:** every fill is stored (`executions` in `data/engine.sqlite`) against the price at decision
  time: the ask (buys) or bid (sells) when the order was sent, or the stop price for a stop fill. Slippage per
  share, in dollars and in R, spread at decision, latency, session and minute. Each closed trade's journal row
  has entry, exit and total slippage. `exec_stats` (WebSocket command) averages slippage and latency by role
  and session.
- **Halt bands and trade risk:** the preview and the open position show the loss-side band's distance in $ and R,
  and when the band sits before the stop, the estimated loss if a halt reopens `halts.gap_risk_pct` (10%,
  PLACEHOLDER) past it. Chart band labels show their distance in R.

## Journal, session trades, ticker log (trader request 2026-12-20)

- **% lines** from the current session's high: PM high in pre-market, HOD in regular hours, AH high after 4 PM.
- **Trades button** (top, near P&L): this session's trades on the ticker. Entries are numbered 1, 2; adds are 1+1; partial exits are 1a, 1b, 1c.
- **Journal button**: opens a separate window (`journal.html`) that can stay open any time the engine runs. Tabs:
  - Calendar: the month by weekday, with totals and costs.
  - Day: the per-trade sheet (bought/sold, averages, fees, HTB, realized/unrealized, gross/net).
  - Tickers: every scanned or traded ticker, with session volumes, float, high/low, fees, % up, borrow rate and a chart thumbnail.
  All filled automatically. Notes fields (x, strategy, data/software cost, interest) are editable.
- **Fees**: IBKR reports one commission total. SEC (Section 31, $20.60 per $1M on sells) and FINRA TAF ($0.000195/share, max $9.79) are estimated and split out; the rest is shown as commission. Locates and ECN show 0 on IBKR (no per-trade locates, no ECN line items).
- A chart thumbnail is saved to `data/thumbs/` when a trade closes.
- "slip" in the Trades log is slippage only: the fill against the price when the order was sent (stops: against the stop price). It is not the trade's total loss.

## Chart and journal additions (trader request 2026-12-21)

- **Chart toolbar** (each chart): timeframes 5 sec, 1, 5, 15 min, Daily; **Vol profile** (gray volume-at-price bars for the candles on screen; exact from tick data, else spread over each candle's range); **Footprint** (sold at the bid × bought at the ask at each price per candle, 3:1 imbalances highlighted, POC outlined, delta under the candle; zoom in to read the numbers; only candles the app streamed have it); **✕** closes that chart so the other gets the width, **+ chart** brings it back.
- **5 and 15-min charts** span several days (IBKR 5-min history, extended hours).
- **Session shading**: pre-market blue, after hours purple, overnight dark, regular hours plain.
- **Trades button**: the popup's ✕ works; while it's open every entry (filled circle) and exit (ring) is drawn on the charts with its label and price, one colour per trade.
- **Scanner** heading above the movers table with the source, last scan time and errors. Trades and Alerts scroll separately.
- **Hotkeys**: Shift+X panic this ticker, Shift+5 target 5R, Shift+G guard OK (the Ctrl versions still work). Ctrl stays for targets 1-3R and Flip because Shift already does something there.
- **Journal**: Day sheet starts with Date and Setup and ends with chart links (whole day and each trade, saved after each trade and at 16:05 / 20:05 ET). Setup is filled automatically from the day type (FGD, SGD, OEGD, OEGU, GnC, FRD; thresholds in `setups` in the config) and can be corrected. Tickers tab is grouped Ticker → Setup → Pre-market → Regular hours → Close → After hours → Volume → Borrow → Trade, with % at PM high, open, HOD, % down from HOD, % at close and % close from HOD. Calendar days are tinted green/red and hovering the ticker count lists them. **Account growth** tab: the virtual balance after every trade, return and max drawdown.

## Markers, volume, history, pattern odds (trader request 2026-12-21, second list)

- **Trade markers**: longs are circles, shorts are triangles (pointing up for buys, down for sells); entries hollow, exits solid. They show on every timeframe, the 5-sec chart included (a VWAP/candle alignment bug hid them there).
- **Trades box**: over the right-hand column, under the ticker/position/quote rows; it never covers a chart.
- **History fills the chart** on every timeframe: the previous day's 1-min bars, the last hour of 5-sec bars, five days of 5-min bars, a year of daily bars; each chart opens zoomed so the candles fill it.
- **Volume bars** under the candles: green = bought at the ask, red = sold at the bid; gray where there's no trade-by-trade split (history).
- **Footprint**: turning it on zooms in so the numbers are readable.
- **Patterns** (`engine/patterns.py`): 38 candle and chart patterns (candles; flags; double and triple tops/bottoms; ascending, descending and symmetrical triangles/pennants; rising and falling wedges; channels; head & shoulders and inverse; ABC pullback/bounce with the B level broken; range, structure and VWAP breaks) on 1, 5 and 15-min bars, with odds kept per timeframe and counted by ticker-day plus order-flow confirmation (bar delta, delta divergence), tagged on the candles and listed in the HUD. Odds are never assumed: every signal is recorded with what happened next (+1 ATR before -1 ATR within 30 bars, and the move after 15 bars net of the spread), compared with ordinary bars, with a 95% range, a correction for the number of patterns tried, and a held-out check. Below 30 records it says "not enough data". Journal → **Pattern odds** lists them all. Demo results stay in memory and never count.
- **Account growth**: running sheet (Date, daily percent +/-, Principle, Daily amount).

## Ladder, layout, volume and $ volume (trader request 2026-12-21, third list)

- **Trend lines** show % up or down from their earlier end to their later end, updating while dragged.
- **⇅ Stack** (left chart's toolbar) puts the charts one above the other; **⇆ Side by side** switches back. Remembered.
- **Level 2 ladder** (default; "Venue list" switches to the old view): every cent from the deepest bid to the deepest ask, sizes summed across venues, orders 5× the book's median size highlighted, today's volume at each price. IBKR is asked for 50 rows a side (`data.depth_rows`); it sends what the subscription allows. Hidden/iceberg orders never show.
- **Volume bars**: scale on the right axis; hovering a candle shows volume, bought/sold and $ volume.
- **$ volume boxes**: just above the volume bars when a candle's $ volume is 3× the 20 candles before it on that chart, with buy % or sell % where trade-by-trade data exists. **Large prints** in time & sales (10× the ticker's median print and $10k+) are highlighted with their $ value.
- The $2k virtual account carries over from day to day; only the daily loss counters reset.

## Saved scans (trader request 2026-12-21)

The scanner panel has a picker: **Live** (the movers the app is watching now) or any saved scan.
- **Intraday movers: up 30%+ from previous close at any time today** (high of the day vs previous close, so a stock that ran and faded still shows; this is the scan behind the live mover alerts).
- **Next-day prep: closed up 20%+ from today's open** (after 4:00 PM ET it uses the 4:00 PM close).
- **Criteria** shows and edits a scan (% up, price range, volume, $ volume, rerun after the close). **+ New** saves another; **Run** scans now. Results are kept by day (date picker).
- Scans run when the app starts (so opening after hours still finds the day's movers), every 5 minutes 4:00 AM–4:00 PM ET and once at 4:05 PM ET.
- Candidates: IBKR top % gainers, top gainers since the open, hot by volume, most active, after-hours gainers and opening gaps, plus every mover the app recorded today; with Alpaca keys, every US stock's daily bar too. Each candidate's day comes from one IBKR snapshot. [VERIFY on the account: snapshot high includes pre-market; volume units]
- Definitions: `data/scans.json`; results: `data/scans.sqlite`.

## Win rate after costs, R stats, 2.5R line, short locate and borrow (trader request 2026-12-25)

- **Journal → Calendar** has a month / all-time table: trades, win rate before costs and after costs (side by side, with W/L counts), break-even win rate (avg loser R ÷ (avg winner R + avg loser R), from your own net results), average winner and loser in R (net), average R per trade, and how many shorts were closed the same day. The after-costs win rate is green when it is at or above the break-even rate.
- The W/L count now counts after costs: a trade up 21 cents that lost on commission is a loss.
- **Shorts:** each closed short has its locate and borrow taken off its net, so they count in win rate and R. Locate is typed per ticker per day on the day sheet (IBKR sells no locates: normally $0). Borrow is estimated per night held from the fee rate logged that day (102% of price rounded up to a dollar × rate / 360) until IBKR's actual charge is typed in "Borrow Actual". A short closed the same day is taken as $0 borrow and marked unverified ("?"). The calendar's Locate fees and Borrows lines now add up the trades (no separate monthly borrow field, so nothing counts twice).
- **Chart:** a 2.5R line (orange) alongside 1R, 2R and 3R, before and after entry.

## Footprint entry signals (trader request 2026-12-25)

`engine/fpsignals.py` reads the buying and selling at each price inside each closed 1/5/15-min bar and flags, at a level that matters (high/low of day, VWAP, a 20-bar break), in both directions:
- **Absorption**: heavy ask buying in the top quarter near HOD but the bar closes in its lower half (short); mirror at the low.
- **Stacked imbalances**: 3+ prices in a row at ~3:1 (ask at a price vs bid one below), bar closing in that direction.
- **Delta divergence**: a new 20-bar high on under half the delta of the previous high (short); mirror at lows.
- **Trapped traders**: a new high made with heavy buying at the top, then the next bar closes below that buying (short); mirror.

Each signal is recorded with its outcome in the pattern book (same 1-ATR test, base rate, ticker-day clustering and "not enough data" until 30 signals over 10 ticker-days). On the chart (Patterns toggle) they are diamonds with a short name (Abs, Stk, Δdv, Trap), green for long and red for short, faded until there is enough data and gold-edged once measured as an edge. Hover shows the reason, a suggested stop and the track record. A marker is hidden only when the position's target is under 2.5R; otherwise it shows "no target set". Guidance only: nothing is placed or blocked. Needs real-time tick data (an IBKR market data subscription).

## Marked R vs R got, and timing what-ifs (trader request 2026-12-25)

- The target you click or key in a trade is saved as its **marked R**; the journal compares it with the R you actually got (after costs) and how often price reached it.
- **Journal → Timing what-ifs** replays fixed rules on every closed trade from the 1-minute bars saved around it (30 min before entry to 60 min after exit, `trade_bars` in engine.sqlite): exits at 1R/2R/2.5R/3R; closing 1, 2, 5, 15 min sooner or later (a later exit stops out if the stop was hit); entering 1, 2, 5 min sooner or later (same stop price, so R and size change; missed trades counted). Each shows win rate and average R after costs and the change from what you actually did. Hindsight best is shown separately. "Not enough data" until 20 trades (`journal.whatif_min_trades`).

## Exit timing detail and mover low/high times (trader request 2026-12-26)

- **Timing what-ifs** also shows, per trade and on average, the best price between entry and your exit (profit given back) and the best price in the hour after it, before the stop (left early), e.g. in at 1, out at 1.5, price reached 2 before or after the exit.
- **Journal → Mover low/high times**: for every mover day (app-recorded movers and the intraday scan's finds), the regular-hours low and high of day and their ET times, which came first, and minutes between them. Medians with the middle-half range and n, low-first and high-first days kept apart, drift in minutes per trading day over the last 20 dates (10+ dates needed), "not enough data" under 20 mover days. Collected from IBKR 1-minute history in Paper (past mover days backfilled, up to 40 per 10 minutes; today's after 16:05 ET) into data/daytiming.sqlite. After-the-fact statistics on stocks picked because they moved.
- **Smaller swings**: zig-zag legs (low → next high, high → next low) that count once price turns a set % from its last extreme (default 5%, changed in the tab with Apply; remembered, and every recorded day is recalculated from its saved minute bars). Shows swings per day, time and size of up and down legs, and when swing lows and highs fall by half hour. **High of day → lowest point after it**: minutes, % drop and clock time.
- **This PC** (Journal tab): each time the engine starts it reads total and free RAM, the processor and core count, and free space on C: and D:, logs one line ("PC check: …") and saves it to `data/pc_info.json`. Read only; nothing is sent anywhere. Used to judge whether a built-in backtester fits.
