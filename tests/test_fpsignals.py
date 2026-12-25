from engine.fpsignals import detect
from engine.patterns import B


def flat(n=22, px=5.0):
    """n quiet bars around px with small balanced footprints."""
    bars = [B(i * 60, px, px + 0.05, px - 0.05, px, 2000) for i in range(n)]
    cells = [{round(px - 0.05 + k * 0.01, 2): [100, 100, 0] for k in range(11)} for _ in range(n)]
    return bars, cells


def names(out):
    return {o["name"] for o in out}


def test_absorption_at_high_of_day():
    bars, cells = flat()
    bars.append(B(22 * 60, 5.10, 5.30, 5.08, 5.12, 9000))
    cells.append({5.30: [3000, 200, 0], 5.28: [2500, 300, 0], 5.20: [300, 400, 0], 5.12: [300, 800, 0], 5.08: [200, 900, 0]})
    out = detect(bars, cells, 0.10, 0.01, hod=5.30, lod=4.95, vwap=5.0)
    assert "fp_absorb_bear" in names(out)
    s = next(o for o in out if o["name"] == "fp_absorb_bear")
    assert s["stop"] == 5.31 and s["dir"] == -1 and "absorbing" in s["reason"]


def test_stacked_buy_imbalances_through_the_high():
    bars, cells = flat()
    bars.append(B(22 * 60, 5.00, 5.12, 5.00, 5.11, 8000))
    cells.append({5.00: [100, 400, 0], 5.01: [1500, 300, 0], 5.02: [1600, 200, 0], 5.03: [1800, 250, 0], 5.04: [900, 600, 0]})
    out = detect(bars, cells, 0.10, 0.01, hod=5.12, lod=4.95, vwap=4.98)
    assert "fp_stack_bull" in names(out)


def test_delta_divergence_at_new_high():
    bars, cells = flat()
    bars[15] = B(15 * 60, 5.0, 5.20, 5.0, 5.18, 9000)
    cells[15] = {5.18: [5000, 1000, 0]}                          # +4000 at the earlier high
    bars.append(B(22 * 60, 5.15, 5.25, 5.14, 5.20, 6000))
    cells.append({5.20: [2000, 1500, 0], 5.24: [500, 400, 0]})   # +600 at the new high
    out = detect(bars, cells, 0.10, 0.01, hod=5.25, lod=4.95, vwap=5.0)
    assert "fp_div_bear" in names(out)


def test_trapped_buyers_and_sellers():
    bars, cells = flat()
    bars.append(B(22 * 60, 5.00, 5.20, 5.00, 5.18, 9000))
    cells.append({5.18: [3000, 300, 0], 5.20: [2000, 200, 0], 5.05: [500, 500, 0]})
    bars.append(B(23 * 60, 5.17, 5.18, 5.05, 5.08, 7000))
    cells.append({5.08: [300, 2000, 0], 5.12: [400, 1500, 0]})
    out = detect(bars, cells, 0.10, 0.01, hod=5.20, lod=4.95, vwap=5.0)
    assert "fp_trap_bear" in names(out)

    bars, cells = flat()
    bars.append(B(22 * 60, 5.00, 5.00, 4.80, 4.82, 9000))
    cells.append({4.80: [200, 2500, 0], 4.82: [300, 2600, 0], 4.95: [500, 500, 0]})
    bars.append(B(23 * 60, 4.83, 4.95, 4.82, 4.92, 7000))
    cells.append({4.92: [2000, 300, 0]})
    out = detect(bars, cells, 0.10, 0.01, hod=5.05, lod=4.80, vwap=5.0)
    assert "fp_trap_bull" in names(out)


def test_quiet_bar_or_no_tick_data_gives_nothing():
    bars, cells = flat(23)
    assert detect(bars, cells, 0.10, 0.01, hod=5.05, lod=4.95, vwap=5.0) == []
    cells[-1] = {}
    assert detect(bars, cells, 0.10, 0.01, hod=5.05, lod=4.95, vwap=5.0) == []
