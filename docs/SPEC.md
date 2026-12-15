# Trading Assistant: Build Specification v1.4

Updated November 16, 2026. Replaces blueprint v0.1 to v0.8 and specs v1.0 to v1.3.

Tags used throughout:
- **[VERIFY]** behavior not confirmed. Test on the IBKR paper account before relying on it, and use the fallback written next to it.
- **[OPEN]** needs the trader's decision. A default is given so building can continue.
- **[PLACEHOLDER]** a starting number with no empirical support, to be tuned from collected data.

---

## 0. Instructions for the builder

1. Build in the phases of Section 15, in order. Don't start a phase until the previous one passes its tests. Phase 1 needs no open question answered.
2. Use the paper account only until the go-live gate in Section 15 is passed. Automated tests run against a simulated broker adapter and the IBKR paper account, never a live account.
3. Every number in this document is a setting in one config file, with the default shown here. Nothing is hard-coded.
4. For each [VERIFY] item, write a small paper test first. Record the result in `docs/verification.md` and use the fallback if the test fails.
5. When rules seem to conflict, these win, in this order: the Order Safety Invariant (6.1), the Risk Engine (Section 3), then everything else.
6. When you reach an [OPEN] item, ask the trader instead of guessing. Use the stated default until answered.

## 1. Purpose and principles

The trader makes the discretionary calls: which ticker, which direction, where the risk level is, and when to enter. The app does the rest:
- sizes the trade and places orders
- protects the position and enforces the loss limits
- exits by the trader's command or by fixed rules
- records data and scores movers against history

Principles:
- Protecting capital comes first.
- One physical key press is one action.
- **Fail closed.** If the app is unsure of its own state, it blocks new entries and keeps protective stops in place.
- Risk-increasing actions need two keys. Risk-reducing actions need one.

## 2. Definitions

All times are Eastern (ET).

**Sessions**
- **Session times:** pre-market 4:00 to 9:30; regular 9:30 to 16:00; after-hours 16:00 to 20:00.
- **Overnight** (20:00 to 4:00; IBKR's overnight session ends at 3:50): stops, kill, escalation and targets keep working, and manual entries are allowed on eligible tickers. Conditional entries never fire overnight. Details in 5.4a and Section 13.

**Price references**
- **Previous close:** the official 16:00 close of the prior trading day.
- **Session highs and lows are kept separate:**
  - **PM high / PM low:** 4:00 to 9:30.
  - **HOD / LOD:** regular session only, 9:30 to 16:00.
  - **AH high / AH low:** 16:00 to 20:00.
- **Reference high:** the high that reversion levels, % down from high, HOD tests and the front-side rule use. It is the PM high during pre-market and the HOD during regular hours. During after-hours and overnight it stays the regular HOD, with the AH high drawn as its own line.
- **Reference low:** the same idea for lows. It is the PM low during pre-market, then the LOD from 9:30 onward, with the AH low drawn as its own line.
- **VWAP:** a running average of price weighted by volume, recalculated on every trade from its anchor time. It re-anchors at every session start: 4:00, 9:30, 16:00, and 20:00 when overnight trading applies. Each session's VWAP starts fresh. Earlier sessions' VWAP segments stay drawn, faded, for reference.
- **% up on day:** last price / previous close − 1.

**Risk and position terms**
- **Risk level:** the price where the trade is invalidated. The stop sits exactly there, with no cushion.
- **R per share:** |average entry fill − original risk level|. Locked at entry, it drives the R lines and the stop ladder.
- **Break-even:** exactly the average entry price. No commissions, locate fees or borrow fees are added.
- **Tranche:** a group of shares covered by one stop order.
- **Focused ticker:** the chart panel with the highlighted border. Every hotkey acts on the focused ticker only.

**Movers and runs**
- **Mover:** a ticker up at least 30% versus the previous close at any point in the day.
- **Red day:** a close below the previous close.

**Short-setup terms**
- **Front side / back side:** a short is back side only after a failed test of the current reference high. Otherwise it is front side.
- **Failed HOD test** (applies to the reference high; starting numbers approved, tuned by the app per scenario in Section 10):
  1. After the high prints, price pulls back at least 3% from it, and at least one 1-min candle completes below it.
  2. Price returns to within 1% of the high. A print above it is a new high, and the test starts over.
  3. A lower 5-sec high forms below the retest high, and price falls at least 1% from the retest high.

  The retest can come 2 minutes or hours after the high.
- **Parabolic candle** (1-min chart). Any one of these qualifies:
  - up at least 10% from the previous 1-min close
  - range at least 3× the average range of today's completed 1-min candles
  - up at least 25% across the last 3 to 5 candles (current high versus the close just before that span)
- **Weakness after a new HOD** [PLACEHOLDER numbers]:
  - The window starts at the HOD print, needs at least 10 seconds and 20 trades, and is capped at 5 minutes.
  - Sell-classified volume is at least 60% of volume traded in the window.
  - At least 2 consecutive 5-sec highs are lower, and below the reference high.
  - A new HOD resets the window.

## 3. Risk Engine

The Risk Engine runs as its own small process, with heavy test coverage.

The limits are fixed percentages of a **sizing balance**. The percentages never change; the dollar amounts follow the sizing balance.

| Setting | % of sizing balance | At $2,000 | At $4,000 |
|---|---|---|---|
| Daily max loss | 2.5% | $50 | $100 |
| Per-ticker daily max loss | 0.5% | $10 | $20 |
| Normal trade risk | 0.1% | $2 | $4 |
| Big trade risk | 0.2% | $4 | $8 |
| Per-trade kill (unrealized loss) | 0.25% | $5 | $10 |

Big risk is 0.2% rather than the original 0.25%, so a big trade has room for slippage before it reaches the kill.

**Sizing balance**
- Starts at $2,000.
- **Below $2,000:** follows the actual account balance down (at $1,800, normal risk is $1.80).
- **From $2,000 up to $3,000:** stays at $2,000.
- **Once the account first reaches $3,000:**
  - At $3,000 or more: follows the actual balance.
  - If it then falls below $3,000, the sizing balance steps down in $250 steps:

    | Account balance | Sizing balance |
    |---|---|
    | $2,750 to $2,999.99 | $2,750 |
    | $2,500 to $2,749.99 | $2,500 |
    | $2,250 to $2,499.99 | $2,250 |
    | $2,000 to $2,249.99 | $2,000 |
    | below $2,000 | actual balance |

  - If the balance recovers within that range, the sizing balance steps back up the same table in $250 steps. For example, recovering from $2,600 to $2,800 moves it from $2,500 to $2,750.
- The balance used is IBKR's net liquidation value at the previous close. It is set once at the start of each trading day, never mid-session.
- Dollar amounts are rounded down to the cent.

**Loss counters**
- **Per-ticker counter:** for each closed trade on that ticker, the app adds the trade's net result if it is negative. Slippage counts. Commissions and fees do not. Wins never offset losses. When the counter reaches the limit, that ticker is locked for the day.
- **Daily counter:** gross losses, the same method across all tickers. Wins never offset losses. When it reaches the limit, all live trading is locked and the app offers paper mode.
- **Attempts:** there is no attempt limit. The dollar caps are the only limits, and attempts are counted only for the journal.
- **Cost ledger:** commissions, regulatory fees, borrow and locate fees, entry count and exit count are recorded per ticker and per day, separate from the loss counters.

**Open-risk caps**
- **Open risk** of a position is shares × distance from average entry to its stop on the losing side, with a minimum of 0. A stop already in profit counts as 0.
- **Budget check:** a new trade's risk, plus open risk on that ticker, must fit the ticker's remaining budget. A new trade's risk, plus all open risk, must fit the remaining daily budget.
- If the trade doesn't fit, it is downsized to fit and the HUD shows "size reduced." If even 1 share doesn't fit, the entry is rejected.

**Kill rule**
- When a position's unrealized loss reaches the kill amount, the app forces a full exit (6.5) and alerts the trader.

**Lockouts**
- Lockouts reset at midnight ET, which is 9:00 pm Pacific.
- A lockout cannot be overridden from the app during the day.

**Robustness**
- **Outside trades:** the app cannot block trades placed in TWS, the IBKR website or the mobile app. The Position Guard (6.9) detects such trades, counts their losses and alerts.
- **Fail closed:** if the Risk Engine is unreachable or its saved state can't be loaded, no new entries are allowed. Stops and exits keep working.
- **Persistence:** state is written to disk on every change, and a restart restores all counters and lockouts.

## 4. Sizing

**Entry cap**
- Long: cap = ask + 2 × spread.
- Short: cap = bid − 2 × spread.

**Share count**
- `shares = floor(risk $ / |cap − risk level|)`.
- Sizing at the cap means even the worst allowed fill stays inside the risk budget.

**Acceptance examples**
- Long, risk level 3.40, ask 3.68, spread 0, $2 risk: cap 3.68, distance 0.28, so 7 shares.
- Same trade with a $0.02 spread: cap 3.72, distance 0.32, so 6 shares.

**Reject the entry if any of these are true**
- No risk level is set, and price is not near the reference high or low (5.1a).
- The risk level is on the wrong side of price for the entry key pressed.
- The distance is under the minimum stop distance: the larger of $0.03 or 2 × spread. [PLACEHOLDER]
- Shares come out below 1.
- The cost exceeds the buying power the broker reports. Use the broker's figure; don't compute it.
- The ticker or account is locked.
- An entry is already pending on that ticker.
- It is a short with no borrow, or shortable shares are below the order size.

**Preview**
- Before entry, the preview recalculates on every quote.

## 5. Entry

**5.1 Flow**
1. Focus the ticker.
2. Set the risk level with a level key or by Ctrl+clicking a candle. The preview shows stop price, distance, shares, dollar risk, and the 1R, 2R and 3R lines.
3. Press an entry key. A risk level above price means short and below price means long. If the key doesn't match, the entry is blocked with a message.
4. The app checks the Risk Engine and the gates (5.3), then sends the order.

**5.1a Automatic stop near HOD or LOD**
- **Applies when:** a short is entered with price 10% or less below the reference high, or a long with price 10% or less above the reference low. The 10% is measured from the level: (high − price) / high, or (price − low) / low.
- Example: HOD $5.00, short entered at $4.60, which is 8% below, so the stop goes at $5.00. A $0.40 distance at $2 risk sizes to 5 shares, before the entry cap adjusts it.
- **Rule:** the stop goes at that level automatically, with the standard stop type from 6.3.
- **If the trader already chose a level:**
  - tighter (closer to price): the trader's level is kept
  - wider: the app uses the HOD or LOD level instead
- The preview shows the automatic level as soon as price comes near it, so the trader sees it before pressing the entry key.
- Every other rule still applies: minimum stop distance, budget checks and gates.
- **When price is not near either level:** an entry with no risk level set is still blocked.

**5.2 Entry order**
- A marketable limit at the cap, Immediate-or-Cancel, with Outside RTH enabled. Any unfilled remainder is cancelled at once.
- [VERIFY IOC in extended hours. Fallback: a DAY limit order whose remainder the app cancels on the first fill report, or as soon as the quote moves past the cap.]

**5.3 Gates**
- **Long:** nothing blocks. A checklist shows as information only: above VWAP, a consolidation low held, stair-stepping up.
- **Back-side short:** allowed.
- **Front-side short:** blocked, with one exception. It is allowed with a warning when all three are true:
  - the latest 1-min candle is parabolic
  - weakness after the new HOD is confirmed
  - the risk level is set at the reference high or above before entry
- Weakness needs tick-by-tick data on that ticker. Without it, the front-side short is blocked.

**5.4 Conditional entries**
- To arm: press T, click the trigger level (a prior candle's high or low, or a consolidation high or low), set the risk level, then press the entry key.
- When price trades through the trigger, the app sizes the trade at that moment and enters, applying the same gates.
- Armed triggers show on the chart, and Esc disarms them.
- **Lifecycle:**
  - A conditional entry is one-shot. It stays armed until it fires or the trader disarms it.
  - While the position it opened is still held, it cannot fire again.
  - It expires once that position is fully exited.
  - No conditional entry fires from 20:00 to 4:00.
  - At 20:00, every conditional entry that has not fired is cancelled. Nothing carries over to the next day.
  - Open positions keep all of their stops and targets through the night.

**5.4a New entries by session**
- 4:00 to 20:00: manual and conditional entries allowed.
- 20:00 to 4:00: manual entries only, and only on tickers IBKR allows overnight. Every other entry rule still applies.
- Overnight entry warning: overnight trading takes limit orders only, and it is unverified whether IBKR keeps a stop working overnight (Section 13). Until that is confirmed, an overnight position may be protected only by the app's own monitor, which needs the app and PC running. The app shows this warning before every overnight entry.

**5.5 Key handling**
- Key auto-repeat is ignored, and keys are debounced 150 ms. [PLACEHOLDER]
- A second entry key on a ticker with an entry pending does nothing.

## 6. Exits and order safety

**6.1 Order Safety Invariant (highest priority)**
- At every moment, the total quantity of all live exit orders on a ticker is less than or equal to the shares held.
- Brief under-coverage, for about one broker round trip, is allowed. Over-coverage is never allowed, because a stop covering sold shares can open an unintended short, and IBKR does not block an oversized sell.
- Every operation is ordered to keep this: reduce or cancel first, then add.

**6.2 Initial stop**
- When the entry fill is reported, the app places one stop-limit for the filled quantity at the risk level. Each later partial fill raises that stop's quantity.
- [VERIFY: attaching the stop as a child order that activates on fill, in every session. If that doesn't work, place it on the fill report.]

**6.3 Stop order specification**
- **Order type:** stop-limit, with Outside RTH enabled.
- **Trigger:** double bid/ask. [VERIFY that this works in extended hours]
- **Limit price:** 2 × the current spread beyond the stop (below for a long, above for a short). Recomputed on every modification.
- **Placement:** exactly at the risk level.
- **Movement:** tighten only. Each new stop must sit on the protective side of current price by at least the minimum stop distance. Moves that fail this check are rejected, not queued.
- **Costs:** never included in any stop.

**6.4 Unfilled-stop escalation**
- Trigger: the stop has triggered but not filled, and the bid has fallen below the limit (long), or the ask has risen above it (short).
- The app re-prices the limit to the current bid or ask, and repeats on every new quote until filled.
- [VERIFY that IBKR accepts changes to a triggered simulated stop-limit. Fallback: cancel; when the cancel is confirmed, send a marketable limit at bid or ask with the same escalation.]

**6.5 Trader exits: exit by modification (approved default)**
- **Full exit (A+R):** the app modifies each covering order so it executes immediately: the stop moves so it triggers now, and the limit is set at bid or ask. No second order exists, so there is no delay and no over-coverage.
- **Partial exit (R or Shift+R):** the app modifies the covering order's quantity to the exit size and makes it execute now. It then immediately places a new stop for the remaining shares at the same level. The remaining shares are unprotected for one round trip, but over-coverage is impossible.
- **Exit price:** a limit at bid (long) or ask (short), with the 6.4 escalation.
- [VERIFY latency. If a modified stop executes slower than a fresh order by more than 100 ms [PLACEHOLDER] in paper or pilot tests, switch to fallback B: change the order type to a plain limit on modify. If IBKR won't allow that, use fallback C, the trader's original method: send the exit first, then reduce or cancel the stop on the fill. Fallback C has a brief over-coverage window, which the Position Guard covers.]
- **Rounding:** 1/2 and 1/4 round to the nearest whole share, with ties rounding up. If the result is the whole position, it becomes a full exit. If it is 0, the action does nothing.

**6.6 Kill**
- When unrealized loss reaches the kill amount, the app makes a full exit as in 6.5, with escalation, and alerts the trader.

**6.7 Tranches (pending partial stops)**
- The trader can protect 1/2 or 1/4 of the shares at break-even, 1R, 2R, 3R or a clicked price.
- To create one, the app reduces the original stop by that quantity, waits for the broker's confirmation, then places the tranche stop.
- Each tranche slides on its own, tighten-only.
- **Coverage ledger:** the app tracks which order covers which shares, and where each came from.
- **Cancelling a tranche:** the app cancels it, waits for confirmation, then adds the quantity back to the original stop.
- **If the original stop no longer exists:**
  - (A) Price has not passed the original level: recreate the stop there and alert the trader.
  - (B) Price has passed the original level: immediately exit those shares in full, with escalation, alert the trader and count the loss.
- Each filled tranche is its own order, so each costs at least $0.35 on IBKR Tiered. The trader chooses how many tranches to use.

**6.8 Targets**
- Targets are app-triggered, so they never rest on the book.
- Target prices come from the entry: 1R, 2R and 3R are measured from the average entry price using R per share.
- The trader sets a target with Ctrl+1, Ctrl+2 or Ctrl+3 (1R, 2R or 3R), or Shift+clicks a price or level.
- Target size defaults to 100%. V cycles the size through 100%, 1/2 and 1/4, and the HUD shows the current choice.
- When price reaches the target, the app runs an immediate exit (6.5).
- **Default target:** on every entry, the app automatically sets a target at 2R for the current target size (100% by default). The trader can move it with Ctrl+1, Ctrl+2, Ctrl+3 or Shift+click, change its size with V, or clear it with Esc.

**6.9 Position Guard (always on)**
- Every second, and on every order event, it compares the broker's position and open orders with the app's ledger.
- **Wrong side or too large:** it immediately flattens with a marketable order, cancels every order on that ticker, alerts the trader and counts the loss.
- **Smaller than expected, or unknown orders** (such as one placed in TWS): it alerts and blocks new entries on that ticker until the mismatch is resolved.

**6.10 Stop-move actions**

The same keys work for long and short; the app applies each side's rule.

| Action | Long | Short |
|---|---|---|
| Break-even | stop to average entry | same |
| 1R / 2R / 3R | entry + 1, 2, 3 × R | entry − 1, 2, 3 × R |
| Slide one step | raise by the step (0.5R default) | lower by the step |
| Level key (Q W E / Z X C) | low-side keys apply | high-side keys apply |
| Clicked candle | that candle's low | that candle's high |
| Drag the stop line | any valid price | any valid price |

**Worked example:** long 7 shares at 3.68, stop 3.40, R = 0.28. Break-even is 3.68, 1R 3.96, 2R 4.24, 3R 4.52. At 4.24 the trader sells 1/2: 3.5 rounds up to 4 shares. A new stop covers the remaining 3 shares, and the trader moves it to break-even, 3.68. A move to 2R while price is at 4.00 is rejected because 4.24 is above price.

## 7. Charts and interface

**Layout**
- Six ticker panels. Each has two charts, 1-min and 5-sec by default.
- Each chart can switch among 5-sec, 1-min, 15-min, 1-hour and daily.
- Everything drawn on a ticker appears on all of that ticker's charts.

**Application shell**
- The app runs in a desktop shell (Electron or Tauri) so it owns the keyboard. A browser would take over Ctrl and Alt combinations.
- It supports multiple monitors.

**Overlays**
- Pre-entry 1R, 2R and 3R lines, moving with price and the selected risk level.
- R lines locked at entry from the original risk. They never move, even when the stop moves or shares are sold. Above 3R, the chart shows the actual R multiple.
- Each stop and target line, drawn per tranche.
- HOD, LOD, PM high and PM low lines, and VWAP.
- Reversion levels at 10%, 20%, 30%, 40%, 50% and 60% below the reference high (price = high × (1 − pct)). They stay visible after price touches them, and recompute on each new high. Each tier has its own color, and none matches VWAP's color.
- % down from the reference high.
- PM high/low, HOD/LOD and AH high/low as separate, labeled lines.
- % up on the day, from the previous close.
- For multi-day runners, the compounded run percentage.
- Pre-entry short R levels with the reference high as the risk level, and auto-sized shares.
- The ticker name as a subtle grey watermark in each chart background.

**HUD and panels**
- **Position HUD:** shares per tranche, average entry, stops, open R, realized P&L, total R for the trade, ticker loss used and remaining, daily loss used and remaining, borrow availability and fee, and the target size setting.
- **Banners and lists:** a lockout or paper-mode banner, a list of armed triggers, an alerts panel, and tuner change notices (Section 10).
- **Hotkey panel:** F12 toggles a panel listing every key, adapted to the current side. Each action also has an on-screen button. Keys are editable in settings.

**History**
- Scroll and zoom back on any timeframe, plus a "go to date" box.
- One live stream per ticker builds the live bars. 15-min and 1-hour bars are derived from 1-min bars.
- Historical requests go through a queue of about 6 per minute, which keeps the app under IBKR's limit of 60 per 10 minutes.
- The watchlist is prefetched before the open, and everything is cached so nothing is requested twice.
- IBKR doesn't serve bars of 30 seconds or shorter older than six months, so the app keeps its own.

**Charting library**
- TradingView Lightweight Charts, which requires a visible TradingView attribution.

## 8. Hotkeys (proposed defaults, all editable)

**Design**
- Left hand on the keyboard, right hand on the mouse.
- Highs are on the top letter row and lows on the bottom row.
- Entries need two keys. Exits and stop moves need one.
- D is left unassigned as a buffer between the S and F entry keys.

| Context | Key | Action |
|---|---|---|
| Focus | F1 to F6, or click a panel | Focus ticker panel 1 to 6 |
| Focus | ` (backtick) | Type a ticker into the focused panel (Enter loads, Esc cancels) |
| Levels | Q / W / E | HOD / PM high / last completed 1-min high |
| Levels | Z / X / C | LOD / PM low / last completed 1-min low |
| Levels | Ctrl+click a candle | That candle's high (if above price) or low (if below) |
| Entry | Shift+S / A+S | Big short / normal short |
| Entry | Shift+F / A+F | Big long / normal long |
| Entry | T | Arm a conditional entry (5.4) |
| Stops | B | Stop to break-even |
| Stops | 1 / 2 / 3 | Stop to 1R / 2R / 3R |
| Stops | G | Slide the stop one step tighter |
| Stops | Drag the stop line | Stop at that price |
| Tranches | Shift+B / Shift+1 / Shift+2 / Shift+3 | Protect 1/2 at break-even / 1R / 2R / 3R |
| Tranches | Alt+B / Alt+1 / Alt+2 / Alt+3 | Protect 1/4 at the same levels |
| Exits | R / Shift+R | Sell or cover 1/2 / 1/4 |
| Exits | A+R | Close the focused ticker |
| Targets | Ctrl+1 / Ctrl+2 / Ctrl+3, Shift+click | Set a target at 1R / 2R / 3R / clicked price |
| Targets | V | Cycle target size: 100%, 1/2, 1/4 |
| Cancel | Esc | Clear the risk level, cancel an unfilled entry, disarm triggers, clear targets. Never touches stops or positions. |
| Panic | Ctrl+X | Panic on the focused ticker: flatten its position, cancel all its orders, disarm its conditional entries and clear its targets |
| Panic | Ctrl+Shift+X | The same on every ticker |
| Help | F12 | Toggle the hotkey panel |

**A+R versus Ctrl+X:** A+R closes the focused position and leaves any conditional entries that have not fired. Ctrl+X clears everything on that ticker.

**How level keys behave**
- Before entry, a level key sets the risk level.
- After entry, it moves the stop to that level, tighten-only. Top-row keys apply to shorts and bottom-row keys to longs.

**Note on the A+ chords**
- The A+ chords are custom: the app treats a held A as a modifier. So A does nothing on its own, and tickers are typed only in the backtick box.

## 9. Signals and alerts

**Order-flow data**
- Built from IBKR tick-by-tick trades and bid/ask quotes, which come with Level 1 data.
- Computed values: buy and sell volume classified against the quote, delta, cumulative delta, volume at each price, imbalances, absorption, a per-second quote imbalance, and TPO.
- These are computed as signals, not drawn. Footprint and TPO charts can stay in Webull or TradingView.

**Tick-by-tick slots**
- IBKR limits how many tickers can stream tick-by-tick at once. The app reads its limit at startup. [VERIFY the number for this account]
- Slots go first to open positions, then the focused ticker, then others.
- A ticker without a slot cannot use the front-side short exception.

**Two signal layers**
- **Micro (seconds to minutes):** entry timing. This covers weakness after a new HOD, failed HOD tests, and parabolic candles.
- **Macro (minutes to hours):** direction-change alerts. Inputs include cumulative delta turning over 5, 15 and 30 minutes, lower highs and lower lows on 1-min and 5-min, VWAP or EMA loss, failed HOD tests, and falling volume on rallies. [PLACEHOLDER thresholds]

**Other indicators**
- EMA and MACD are used only if backtests show they add value.
- Level 2 data (NASDAQ TotalView plus EDS through IBKR) is a later, optional addition.

## 10. Adaptive tuner (self-correcting criteria)

**Purpose**
- Improve the placeholder criteria from real outcomes, and tell the trader each time one changes.

**What it may change**
- The weakness, parabolic, failed-HOD-test and macro-alert parameters.

**What it never changes**
- Risk limits, sizing, the kill rule, stop placement or execution, lockouts, or the minimum stop distance.

**Ground truth (how the app decides a signal was right)** [PLACEHOLDER numbers]
- **Failed HOD test,** graded in hindsight by how far price falls from the reference high before any new high, by the end of the session:
  - **Correct:** price falls at least 25%.
  - **Strong:** price falls at least 45%. This is weighted most heavily when judging which criteria work.
  - **Wrong:** price blows past the high first.
  - Example: the high is $5.00 and the test is flagged at $4.95. Reaching $3.75 (25% down) before breaking $5.00 is correct, and reaching $2.75 (45% down) is strong. Dipping to $4.60 and then breaking $5.00 is wrong.
- **Reversal signals, including those fired while back side** (weakness and macro direction changes, in either direction):
  - **Correct** if, before the signal is invalidated, price moves at least 15% in the signaled direction, **or** the structure turns:
    - bearish signal: a lower high forms
    - bullish signal: a higher low forms
  - **Wrong** if invalidated first: a new high for a bearish signal, a new low for a bullish one.
  - A lower high or higher low is measured on completed 1-min candles against the level at the signal.
  - This 1-min rule applies only to grading reversal signals. Everywhere else the earlier rules stand: the failed HOD test (Section 2, step 3) and the weakness rule both use 5-sec lower highs.
- The app also records whether each signal reached the 10%, 20%, 30%, 40%, 50% and 60% tiers, so the thresholds can be re-chosen from data later.
- A label is final only once the outcome is known.

**One category first, split only when it helps**
- All failed HOD tests are tuned as **one category** with one parameter set.
- The main goal is telling a **true failure** (price falls) from a **false failure** (every criterion was met, then price blew past the high).
- For each graded test, the app compares true and false failures on:
  - session
  - price tier
  - shares-outstanding bucket
  - Day 1 versus multi-day runner
  - time since the high
  - pullback depth
  - volume and sell-delta at the retest
  - catalyst type
- It splits off a scenario with its own parameters only when all of these hold:
  - the scenario has at least 30 graded tests
  - its own parameters clearly beat the single category on held-out data
  - the improvement holds over later sessions
  Otherwise everything stays in the one category.
- After each session, the app reports which criteria best separated true from false failures, so you can see what it learned.
- The same approach applies to the weakness and macro signals.

**Measures**
- Precision: the share of signals followed by a reversal.
- Recall: the share of reversals preceded by a signal.
- Lead time.
- False-signal cost: how far price rose after a wrong signal, which measures squeeze risk.

**Method**
- The live version keeps running while candidate versions, each a small change, run in shadow on the same live data and on stored history.
- Evaluation runs after each session close.
- A candidate replaces the live version only when all of these hold:
  - at least 30 new labeled events since the last change [PLACEHOLDER]
  - better results on held-out data that was not used to choose it
  - each parameter moves at most 10% per change and stays inside hard bounds
  - false-signal cost is no worse

**Approval rule (confirmed)**
- Changes that make the front-side short gate stricter apply automatically.
- Changes that loosen it need the trader's one-click approval, because front-side shorts carry squeeze risk.

**Notification**
- When a new version goes live, an on-screen banner and log entry show what changed (old to new), the evidence, and accuracy before and after.
- Every version is kept, with one-click rollback.
- A new version applies to new signals only, never to an open position.

**Why it waits for the session close**
- Outcomes aren't known until a move plays out, and tuning on single events chases noise.
- Major reversals are rare, so learning is slow.
- The app reports its real accuracy, which may stay modest.

## 11. Scanner and mover scoring

**Live discovery**
- IBKR market scanners (top % gainers, including pre-market and after-hours scanners) plus a manual watchlist. [VERIFY coverage in each session]
- Alpaca market data is the fallback.

**Criteria**

| Criterion | How it is computed |
|---|---|
| Float | Shares outstanding from SEC data, labeled as a proxy. No free point-in-time float source was found. |
| Shares outstanding | SEC filings |
| Turnover | volume / shares outstanding |
| Market cap | price × shares outstanding |
| % up on day | from the previous close |
| Volume and dollar volume | dollar volume = sum of price × size |
| Catalyst | news classified by keyword rules (v1); an AI classifier optional later, at extra cost |
| Sympathy | today's movers in the same SEC industry code, or sharing catalyst keywords; a rough method |
| Earnings proximity | next date estimated from filing cadence, flagged as an estimate |
| Run context | run day, compounded run %, retracement from run high |
| Extension | from VWAP and from the previous close |
| Timing and price | session, time of day, price |

**Scoring**
- Every criterion is scored against comparable past movers. A missing value is shown as "missing" and lowers confidence.
- Method: transparent bucketed or nearest-neighbor comparison. Statistical or machine-learning models come later, validated on out-of-sample data.
- Output:
  - a percentile for each criterion
  - continuation and fade probabilities on a threshold grid, with N comparable past movers and a confidence level
  - which criteria drove the result
  - a flag on small samples
- This is decision support, not a prediction.

**Outcome labels**
- **Day label:** close above the previous session's high is strong continuation; above the previous close is continuation; below the previous close is a fade.
- **Path outcomes:**
  - Fades: drops from the PM high and from HOD at 10%, 20%, 30%, 40%, 50% and 60%.
  - Continuation: extensions above the PM high of 10%, 25%, 50% and 100%.
  - Each is measured over the rest of the day, plus the next day for multi-day runners.

**Multi-day runs**
- **Base:** the close before Day 1.
- **Run %:** price / base − 1, compounded. Example: +40% then +15% is 61%. Red days are handled automatically: +40%, −10%, +20% is 51%.
- **Tracked per run:** day count (red days included), run high, and drawdown.
- **End of run:** a 50% retracement of the total gain at a close, or 3 consecutive red days.
- **Intraday:** a 50% retracement only raises a "run may be over" warning. The bounce or continuation that follows is logged.

**Dilution risk scorer (SEC filings)**
- Inputs, in priority order:
  1. offerings priced at or near market (public, registered direct, PIPE)
  2. an active ATM program with remaining capacity, and any minimum sale price versus current price
  3. in-the-money warrants and convertibles
  4. equity lines and their floor prices
  5. shelf registration, remaining capacity and baby-shelf limits
  6. thin cash runway or going-concern language
- Also: exchange deficiency notices, reverse-split history, recent offering cadence.
- Rule example: if dilution is allowed only above price X and the stock is above X, the score rises.
- Output: a score by type, a short summary, filing links and a confidence level. These are estimates.

**Catalyst categories**
- FDA and clinical results
- earnings and guidance
- contracts, partnerships and government or defense awards
- M&A and buyouts
- uplisting and listing changes
- reverse split
- offerings and dilution filings
- going-concern or delisting notice
- short-seller report
- patent and IP news
- AI, crypto and other hype themes
- insider buying
- index inclusion
- SPAC and merger news
- sympathy move
- no identifiable news

## 12. Data, collection and storage

**Sources (lean tier)**

| Source | Use | Cost |
|---|---|---|
| IBKR Level 1 | live quotes, tick-by-tick, scanners | about $4.50/month plus a $10 bundle, waived at $30/month in commissions [VERIFY] |
| Alpaca free Basic plan | history since 2016 (full consolidated data once older than 15 minutes), 200 calls/minute, news API with Benzinga content since 2015 | $0, needs an Alpaca account (paper is enough) [VERIFY news terms] |
| SEC EDGAR | shares outstanding, filings, dilution inputs | $0, 10 requests/second, declared User-Agent |

- **Survivorship risk:** Alpaca's coverage of delisted tickers is unverified. [VERIFY]
- **Reverse splits:** keep share counts and prices split-adjusted consistently.

**What the app records**
- 1-sec, 5-sec and 1-min bars for every tracked mover, plus next-day backfill from Alpaca.
- Tick-by-tick data for tickers holding slots.
- A timestamped signal log: parabolic flags, new-HOD prints, weakness readings, HOD tests, reversion-level touches, 50%-retracement events and what followed, VWAP crosses.
- Multi-day run state.
- Daily snapshots of shares outstanding and float proxies.
- Shortable shares and borrow fee for every mover, each time they change.
- Every trade: setup tag, risk level, stop moves, slippage, costs and outcome labels.
- Every tuner version.

**Storage policy**
1. Kept permanently: bars with buy and sell volume, delta and per-second quote imbalance, plus the signal log and journal. Estimated at a few GB per year.
2. Raw trades are kept only for tickers traded or flagged, compressed (Parquet), for 90 days by default, then archived or deleted. Estimated at tens of GB per year.
3. Raw bid/ask quotes are never stored. Only the per-second imbalance computed from them is.
4. No screenshots. Trades are replayed from stored data, with an optional small thumbnail per trade.
5. All writing runs in a low-priority background process in batches, ideally on a drive separate from Windows. The app warns when the system drive falls below 20% free space.

These sizes are unmeasured estimates. The app logs actual daily use so limits can be set from real numbers.

## 13. Broker and execution environment

**IBKR Pro (chosen)**
- **API:** IBKR Lite accounts get no API access.
- **Commissions:** Tiered pricing, $0.35 minimum per order. That is about $0.70 per round trip, plus $0.35 per extra tranche or partial sell.
- **Market data:** native 5-sec bars only. Finer bars are built from tick-by-tick data.
- **Extended hours:** no market orders and no plain stops outside regular hours, so every exit is a limit-based order.
- **Rebates:** marketable orders remove liquidity and pay fees, so exits don't earn rebates.
- **Borrow:** IBKR charges borrow fees, not per-trade locate fees. The fee basis is 102% of the prior settlement price, rounded up to a whole dollar.
  - IBKR sources conflict on whether a short closed the same day pays any fee. [VERIFY]
  - The app shows availability and fee live per ticker, and logs both.
  - The app blocks a short when shortable shares are below the order size.
  - There is no per-trade confirmation until the trader sets a fee threshold from the logged data. [OPEN]
- **Paper account:**
  - fills are simulated from the top of the book
  - stops are always simulated
  - shorting needs approval on the live account
  - the live account must be funded
  - market data is shared with the live account and can't be used by both at once
- **Overnight session (manual entries and all exits):**
  - IBKR runs its own overnight venue, IBKR Eos. Overnight trading accepts limit orders only.
  - [VERIFY] whether IBKR keeps a stop-limit working overnight. If not, the app's own monitor watches price and sends the exit as a marketable limit order with escalation. That only works while the app and PC are running.
  - Many small caps are not eligible overnight. For those, no exit is possible until 4:00, and the HUD shows "no overnight protection" on any such position held after 20:00.
  - Five exchanges plan to add an overnight session (9:00 pm to 4:00 am) from December 6, 2026. Re-check eligibility once that launches.
  - The lockout reset at midnight falls inside this session and doesn't affect exits.
- **Gateway sessions:** IB Gateway/TWS restarts daily and requires a weekly re-login with two-factor authentication. [VERIFY times]
  - Stops stay at the broker during a restart.
  - The app blocks new entries until it reconnects and reconciles.

**Alternatives** (researched November 2026; confirm with each broker before relying on these)
- **Cobra Trading:**
  - Minimum (checked December 2026): Cobra's own site says a $9,000 balance must be maintained in each day-trading account; a comparison site quoting Cobra's account page gives $10,000 to open. No separate shorting minimum is listed. Many reviews still show the older $27,000 to $30,000.
  - Venom by Cobra (sister brand): deposits from $3,000; reported to clear through IBKR. Its platform, API and short inventory are unverified.
  - DAS CMD API: connects to the DAS Trader Pro app running on the PC; one trader reported it at $100/month (unverified, may be dated). The app's broker adapter can target it later.
  - Commissions about $0.003/share, with no per-order minimum.
  - DAS Trader Pro is $125/month, waived at 200,000 shares/month.
  - API access is listed as "contact desk."
- **CenterPoint Securities:**
  - Minimum: no post-PDT change found. Recent sources say $30,000; one says $50,000 standard and $30,000 through its partner program.
  - Deepest hard-to-borrow inventory.
  - DAS fee waived above 250,000 shares/month.
  - Locate fees vary by stock.
- **DAS Trader Pro API:**
  - Covers orders, modifications, market data and positions.
  - Unverified: whether DAS stops sit on a server or on the user's PC, which decides whether 6.1 survives an app crash; and whether 1-sec/5-sec history is available.
- **Plan:** build and paper-trade on IBKR behind a swappable broker adapter. Re-evaluate Cobra/DAS if the account grows or hard-to-borrow shorts dominate.

## 14. Architecture, stack and operations

**Processes**
1. **IB Gateway**, the broker connection.
2. **Engine:** Python 3.11+, asyncio and ib_async. Handles market data, the order manager and coverage ledger, the exit engine and the Position Guard.
3. **Risk Engine:** a separate, small process with heavy tests.
4. **Analytics worker** at low priority: backfill, scanner, scoring, filings, tuner.
5. **UI:** a desktop shell (Electron or Tauri) with TypeScript and Lightweight Charts, connected to the engine over a local WebSocket.

**Storage**
- SQLite in WAL mode for state and ledgers.
- DuckDB and Parquet for bars and ticks.

**Tests**
- pytest, plus a simulated broker able to inject fills, rejects, disconnects and race conditions.

**Operations**
- Power settings: never sleep.
- Windows Update active hours set to 4:00 to 20:00 ET, so it never restarts during trading.
- Clock check at startup: block trading if the PC clock is more than 1 second off. [PLACEHOLDER]
- A UPS is recommended.
- **On disconnect:** no new entries, and broker stops stay in place. On reconnect the app reconciles before unlocking.
- **On restart:** state is reloaded and reconciled before trading.

## 15. Build phases, tests and go-live gate

| Phase | Scope |
|---|---|
| 1 | Risk Engine, sizing, order manager, coverage ledger, Position Guard, IBKR paper adapter plus simulated broker, one ticker with 1-min and 5-sec charts, entry and close keys. Run the Section 16 verification tests. |
| 2 | Full stop ladder, tranches, targets, all overlays, the 6-panel grid, hotkey panel, cost ledger |
| 3 | Conditional entries, click-to-set, failed-HOD-test detection, front-side gate, tick-by-tick slot manager |
| 4 | Data collection, history, scanner, journal, storage policy |
| 5 | Order-flow signals, macro alerts, mover scoring, dilution scorer, catalyst classification |
| 6 | Adaptive tuner, once enough data has been collected |

**Acceptance tests (minimum)**

*Sizing*
1. Sizing gives 7 shares with zero spread and 6 shares with a $0.02 spread (Section 4).
2. A trade that doesn't fit the remaining budget is downsized, and one that can't fit 1 share is rejected.

*Risk counters*
3. Per-ticker trades of −2, −2, +6, −2, −2, −2 lock the ticker at $10 of losses, even though the net is −4.
4. A trade that sells 4 shares at +0.30 and is stopped on 3 shares at −0.28 nets +0.36 and adds nothing to the counter.
5. The daily lockout triggers at $50 and survives an app restart.

*Gates and keys*
6. A distance under the minimum stop distance is rejected.
7. A front-side short is blocked without both parabolic and weakness, and blocked when the ticker has no tick-by-tick slot.
8. A held-down entry key produces exactly one entry.

*Order safety*
9. In the simulator, a partial exit fill and a stop trigger at the same moment never produce a short position.
10. A tranche cancel restores the original quantity. Restore cases A and B behave as written.
11. Killing the app mid-trade leaves the stop at the broker, and a restart reconciles correctly.
12. The kill rule fires at $5 of unrealized loss at a $2,000 sizing balance.

*Sizing balance*
13. Before the account has ever reached $3,000: $1,800 gives normal risk $1.80 and a $45 daily limit, $2,600 still gives $2 and $50, and $3,100 gives $3.10 and $77.50.
14. After the account has reached $3,000: a balance of $2,999 sizes from $2,750, $2,600 from $2,500, $2,300 from $2,250, $2,100 from $2,000, and $1,900 from $1,900.

*Sessions, entries and panic*
15. Between 20:00 and 4:00, conditional entries never fire, and manual entries are refused on tickers not eligible overnight. Stops, kill and targets still act.
16. A conditional entry fires once, cannot fire again while its position is open, and expires when that position is fully closed. At 20:00 every conditional entry that has not fired is cancelled.
17. Every entry gets a 100% target at 2R automatically.
18. Ctrl+X on one ticker clears only that ticker; other tickers' positions and orders are untouched.
19. VWAP restarts at 4:00, 9:30, 16:00 and 20:00.
20. A short entered near HOD with no risk level selected gets its stop at HOD. One with a tighter level already selected keeps the tighter level. One with a wider level selected is moved to HOD.
21. After the account has reached $3,000, a recovery from $2,600 to $2,800 moves the sizing balance from $2,500 to $2,750.

**Go-live gate**
- At least 20 trading days of paper trading with zero rule breaches.
- At least 100 trades across at least 30 tickers.
- All sessions covered, longs and shorts, partials, tranches, halts or gaps.
- Forced failures tested: app killed, connection dropped.
- Then a live pilot at minimum size for 2 weeks to measure real slippage, fills and borrow.

These numbers are a judgment, not an industry standard.

## 16. Verification tests (paper, Phase 1)

1. IOC entry orders in pre-market and after-hours.
2. A stop attached as a child order that activates on fill, in every session.
3. The double bid/ask trigger in extended hours.
4. Modifying a stop so it executes immediately: latency versus a fresh order, including the double bid/ask delay. This decides between fallbacks A, B and C in 6.5.
5. Modifying a triggered stop-limit (6.4).
6. Order-modification rate limits.
7. The tick-by-tick slot limit for this account.
8. IBKR scanner coverage in each session.
9. Borrow fee on same-day shorts.
10. Daily restart and weekly re-login times.
11. Alpaca's delisted-ticker coverage, and its news terms.
12. Market data bundle cost.
13. Whether stop-limit orders work in IBKR's overnight session, and which small caps are eligible overnight.
14. When IBKR's daily gateway restart happens relative to the overnight session.

## 17. Upgrade notes

| Tier | Monthly cost | Adds |
|---|---|---|
| Lean (now) | about $5 to $15 | everything above |
| Massive Developer | $79 | 10 years of history, trade-level end-of-day files, vendor-claimed delisted coverage |
| Benzinga history via Massive | +$99 | news back to 2009 |
| Alpaca Algo Trader Plus | $99 | real-time consolidated data, higher limits |
| Level 2 | varies | NASDAQ TotalView plus EDS through IBKR |
| Direct-access broker | platform about $100 to $150 | locate inventory, per-share commissions; worthwhile once volume or hard-to-borrow shorting justifies it |

When a limitation shows up, ask the AI maintaining the app to weigh these options.

## 18. Open questions

1. Borrow fee threshold: to be set once logged data exists.
2. Hotkeys: approved for now; revisit after testing.

