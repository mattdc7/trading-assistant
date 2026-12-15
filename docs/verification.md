# Verification log (SPEC §16)

Every [VERIFY] item gets a paper test. Results are appended to the table by `python -m verification.run <test>`.
Until an item passes, the engine uses the fallback written next to it. Nothing below has been run yet:
the build environment had no IB Gateway.

## How each result changes the app

| # | Item | Setting it decides | If it fails |
|---|---|---|---|
| 1 | IOC entry in pre-market and after-hours | `entry.tif` | set `entry.tif: DAY` (engine cancels the remainder) |
| 2 | Stop as a child order in every session | (engine places the stop on the fill report today) | keep the current behaviour |
| 3 | Double bid/ask trigger in extended hours | `broker.ibkr.stop_trigger_method` | try 4 (bid/ask) or 7 (last or bid/ask) and re-test |
| 4 | Modify-to-execute latency vs fresh order | `stops.exit_method` (A/B/C) | B, then C (C not built yet: needs the Position Guard window) |
| 5 | Modify a triggered stop-limit | `stops.escalation_method` | `cancel_replace` |
| 6 | Order-modification rate limits | escalation re-price throttle | add a per-order throttle |
| 7 | Tick-by-tick slot limit | slot manager (Phase 3) | — |
| 8 | Scanner coverage per session | Phase 4 | Alpaca fallback |
| 9 | Borrow fee on same-day shorts | journal only | — |
| 10 | Daily restart / weekly re-login times | ops runbook | — |
| 11 | Alpaca delisted coverage, news terms | Phase 4 | — |
| 12 | Market data bundle cost | — | — |
| 13 | Stop-limits in the overnight session; eligible small caps | `overnight_eligible()` returns False until checked | app-side overnight monitor |
| 14 | Gateway restart vs overnight session | ops runbook | — |

Also unverified in the adapter itself (`engine/broker/ibkr.py`):
- whether `Submitted` reliably means "triggered" for IBKR-simulated stop-limits (`submitted_means_triggered`)
- whether `PreviousDayEquityWithLoanValue` equals net liquidation at the previous close for this account

## Results

| When | Test | Session | Result | Detail |
|---|---|---|---|---|
