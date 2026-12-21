"""Patterns + order flow, scored only by recorded outcomes (trader request 2026-12-21)."""
from engine.patterns import B, PatternBook, atr, detect, flow_state, wilson, z_for


def flat(n, px=5.0, t0=0, v=1000):
    return [B(t0 + 60 * i, px, px + 0.05, px - 0.05, px, v) for i in range(n)]


def test_bull_engulfing_and_hammer():
    bars = flat(20)
    bars += [B(1200, 5.0, 5.02, 4.80, 4.82, 1000), B(1260, 4.78, 5.05, 4.77, 5.04, 3000)]
    assert "bull_engulf" in detect(bars, atr(bars))
    ham = flat(20) + [B(1200, 5.0, 5.01, 4.60, 4.98, 2000)]
    assert "hammer" in detect(ham, atr(ham))


def test_bull_flag_break():
    bars = flat(20, 5.0)
    t = 1200
    for i in range(6):                                  # pole: +0.20 a bar on volume
        px = 5.0 + 0.2 * i
        bars.append(B(t, px, px + 0.2, px - 0.02, px + 0.2, 5000)); t += 60
    for i in range(4):                                  # flag: drifts down on light volume
        px = 6.18 - 0.05 * i
        bars.append(B(t, px, px + 0.02, px - 0.06, px - 0.05, 800)); t += 60
    bars.append(B(t, 6.0, 6.35, 5.98, 6.32, 4000))      # break above the flag
    assert "bull_flag" in detect(bars, atr(bars))


def test_range_breakout_and_vwap_reclaim():
    bars = flat(20) + [B(1200, 5.0, 5.4, 4.99, 5.35, 4000)]
    names = detect(bars, atr(bars), vwap_prev=5.02, vwap_now=5.03)
    assert "range_break_up" in names and "vwap_reclaim" in names


def test_flow_state():
    assert flow_state(1, 400, 1000) == 1 and flow_state(1, -400, 1000) == -1 and flow_state(-1, 50, 1000) == 0
    assert flow_state(1, None, 1000) == 0


def test_wilson_and_bonferroni():
    lo, hi = wilson(60, 100)
    assert 0.50 < lo < 0.51 and 0.69 < hi < 0.70
    assert abs(z_for(0.025) - 1.96) < 0.01 and z_for(0.05 / 78) > 3.0


def test_outcomes_and_edge_needs_samples(make_engine, monkeypatch):
    e, *_ = make_engine()
    pb = PatternBook(e.cfg, e, ":memory:")
    ins = "INSERT INTO pattern_events (ts, day, symbol, bar_t, name, dir, flow, price, atr, spread) VALUES (?,?,?,?,?,?,?,?,?,?)"  # tf: 1m
    pb.db.execute(ins, (0, "d", "ABC", 0, "hammer", 1, 1, 5.0, 0.1, 0.01))
    bars = [B(60, 5.0, 5.05, 4.97, 5.04, 1), B(120, 5.04, 5.12, 5.0, 5.1, 1)]
    pb.resolve("ABC", bars)
    hit, resolved = pb.db.execute("SELECT hit, resolved FROM pattern_events").fetchone()
    assert hit == 1 and resolved == 1
    # 20 wins out of 20 is still "not enough data" with min_n 30, so no edge is claimed
    for i in range(19):
        pb.db.execute(ins, (i + 1, "d", "ABC", 0, "hammer", 1, 1, 5.0, 0.1, 0.0))
    pb.db.execute("UPDATE pattern_events SET hit=1, resolved=1")
    for i in range(40):
        pb.db.execute("INSERT INTO pattern_events (ts, day, symbol, bar_t, name, dir, flow, price, atr, spread, hit, resolved) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,1)", (100 + i, "d", "ABC", 0, "_base", 1, 0, 5.0, 0.1, 0.0, i % 2))
    st = pb.stats(force=True)["patterns"]["hammer|1m|"]
    assert st["n"] == 20 and st["rate"] == 1.0 and not st["enough"] and not st["edge"] and st["base"] == 0.5
    assert st["days"] == 1                                            # 20 signals, all one ticker-day


def _zig(points, t0=0, v=1000):
    """Bars walking straight between turning points (price, bars to get there)."""
    out, t, px = [], t0, points[0][0]
    for target, n in points[1:]:
        for i in range(n):
            nxt = px + (target - px) / (n - i)
            out.append(B(t, px, max(px, nxt) + 0.01, min(px, nxt) - 0.01, nxt, v)); t += 60
            px = nxt
    return out


def test_head_and_shoulders_breaks_the_neckline():
    bars = flat(10, 5.0) + _zig([(5.0, 1), (5.6, 4), (5.2, 4), (6.0, 4), (5.2, 4), (5.6, 4), (5.25, 4)], t0=600)
    bars.append(B(bars[-1].t + 60, 5.25, 5.26, 5.05, 5.08, 3000))
    assert "head_shoulders" in detect(bars, 0.2)


def test_abc_pullback():
    bars = flat(10, 5.0) + _zig([(5.0, 1), (6.0, 5), (5.4, 4), (5.7, 4), (5.2, 4), (5.3, 2)], t0=600)
    bars.append(B(bars[-1].t + 60, 5.3, 5.8, 5.29, 5.75, 3000))
    assert "abc_bull" in detect(bars, 0.15)


def test_rising_wedge_breaks_down():
    bars = flat(6, 5.0) + _zig([(5.0, 1), (5.5, 4), (5.3, 4), (5.7, 4), (5.5, 4), (5.8, 4), (5.72, 2)], t0=360)
    bars.append(B(bars[-1].t + 60, 5.72, 5.73, 5.4, 5.42, 3000))
    names = detect(bars, 0.15)
    assert "rising_wedge" in names or "channel_break_down" in names


def test_live_bars_feed_all_three_timeframes(make_engine):
    import random
    from tests.test_journal import Clock, et_ts
    c = Clock(et_ts(10, 0))
    e, b, *_ = make_engine(clock=c)
    pb = PatternBook(e.cfg, e, ":memory:")
    rnd, px = random.Random(1), 5.0
    for i in range(9 * 60 * 6):                            # nine hours, a print every 10 s
        px = max(1.0, px + rnd.gauss(0, 0.01))
        b.print_trade("ABC", f"{px:.2f}", 100, ts=et_ts(4, 0) + 10 * i)
    tfs = {r[0] for r in pb.db.execute("SELECT DISTINCT tf FROM pattern_events WHERE name='_base'")}
    assert tfs == {"1m", "5m", "15m"}
    assert pb.db.execute("SELECT COUNT(*) FROM pattern_events WHERE resolved=1").fetchone()[0] > 0
