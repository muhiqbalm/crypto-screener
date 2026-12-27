"""Order Block, FVG, BOS/CHoCH and liquidity sweep on small hand-made candles."""
from __future__ import annotations

import numpy as np

from src.studio import smc


def _arr(rows):
    a = np.array(rows, dtype=float)
    return a[:, 0], a[:, 1], a[:, 2], a[:, 3]          # o, h, l, c


def _idx(x):
    return np.flatnonzero(x).tolist()


# o, h, l, c ; swing high at bar 2 (12.0), bearish candles 3-5, displacement up at 6
OB_ROWS = [
    (10.0, 10.5, 9.5, 10.0),
    (10.0, 11.0, 9.8, 10.8),
    (10.8, 12.0, 10.6, 11.8),
    (11.8, 11.9, 10.9, 11.0),
    (11.0, 11.2, 10.0, 10.2),
    (10.2, 10.4, 9.6, 9.8),     # last bearish candle before the impulse -> the OB (10.4..9.6)
    (9.8, 13.5, 9.7, 13.2),     # closes above 12.0 with a 3.4 body -> OB created here
    (13.2, 13.4, 12.6, 13.0),
    (13.0, 13.1, 11.5, 11.8),
    (11.8, 12.0, 10.3, 10.6),   # first touch of the zone top (10.4) -> bull_retest
    (10.6, 11.0, 10.0, 10.8),   # second touch: no new signal
    (10.8, 10.9, 9.0, 9.2),     # closes below 9.6 -> zone ends
]


def test_order_block_created_on_displacement_and_signals_first_retest():
    o, h, l, c = _arr(OB_ROWS)
    out = smc.order_blocks(o, h, l, c, np.ones(len(c)), swing_len=2, displacement_atr=1.0, mitigation="close")
    assert _idx(out.signals["bull_created"]) == [6]
    assert _idx(out.signals["bull_retest"]) == [9]
    z = next(z for z in out.zones if z.side == 1)
    assert (z.i1, z.created, z.top, z.bottom, z.end) == (5, 6, 10.4, 9.6, 11)


def test_order_block_needs_displacement():
    o, h, l, c = _arr(OB_ROWS)
    out = smc.order_blocks(o, h, l, c, np.ones(len(c)), swing_len=2, displacement_atr=4.0, mitigation="close")
    assert not out.signals["bull_created"].any() and not out.signals["bull_retest"].any()


def test_order_block_wick_vs_close_mitigation():
    rows = list(OB_ROWS)
    rows[9] = (11.8, 12.0, 9.5, 10.6)                  # wick pierces the bottom (9.6), close back inside
    o, h, l, c = _arr(rows)
    by_close = smc.order_blocks(o, h, l, c, np.ones(len(c)), 2, 1.0, "close")
    by_wick = smc.order_blocks(o, h, l, c, np.ones(len(c)), 2, 1.0, "wick")
    assert _idx(by_close.signals["bull_retest"]) == [9]
    assert not by_wick.signals["bull_retest"].any()
    assert next(z for z in by_wick.zones if z.side == 1).end == 9


FVG_ROWS = [
    (10.0, 10.5, 9.5, 10.2),
    (10.2, 12.0, 10.1, 11.9),
    (11.9, 12.5, 11.0, 12.3),   # low 11.0 > high[0] 10.5 -> bullish FVG 11.0..10.5, known at bar 2
    (12.3, 12.8, 12.0, 12.6),
    (12.6, 12.7, 11.2, 11.4),
    (11.4, 11.6, 10.9, 11.3),   # reaches the edge (11.0)
    (11.3, 11.4, 10.7, 11.0),   # reaches the middle (10.75)
    (11.0, 11.1, 10.4, 10.6),   # wick below 10.5 -> filled (wick mode); close stays above
]


def test_fvg_created_at_third_candle_and_retest_edge_or_mid():
    o, h, l, c = _arr(FVG_ROWS)
    one = np.ones(len(c))
    edge = smc.fair_value_gaps(h, l, c, one, 0.4, "edge", "wick")
    mid = smc.fair_value_gaps(h, l, c, one, 0.4, "mid", "wick")
    assert _idx(edge.signals["bull_created"]) == [2]
    assert _idx(edge.signals["bull_retest"]) == [5]
    assert _idx(mid.signals["bull_retest"]) == [6]
    z = next(z for z in edge.zones if z.side == 1)
    assert (z.i1, z.created, z.top, z.bottom, z.end) == (1, 2, 11.0, 10.5, 7)
    by_close = smc.fair_value_gaps(h, l, c, one, 0.4, "edge", "close")
    assert next(z for z in by_close.zones if z.side == 1).end is None


def test_fvg_minimum_size():
    o, h, l, c = _arr(FVG_ROWS)
    out = smc.fair_value_gaps(h, l, c, np.ones(len(c)), 0.6, "edge", "wick")
    assert not out.signals["bull_created"].any()


def _path(closes):
    c = np.array(closes, dtype=float)
    o = np.concatenate([[c[0]], c[:-1]])
    return o, np.maximum(o, c) + 0.1, np.minimum(o, c) - 0.1, c


def test_bos_and_choch_from_confirmed_swings():
    o, h, l, c = _path([10, 11, 12, 11, 10, 11, 13, 12, 11, 10, 9, 8, 9, 10, 9, 7])
    out = smc.structure(h, l, c, swing_len=2, break_on="close")
    s = out.signals
    assert _idx(s["bos_bull"]) == [6]          # first break of swing high 12.1 (no trend yet -> BOS)
    assert _idx(s["choch_bear"]) == [10]       # close below swing low 9.9 against the up trend
    assert _idx(s["bos_bear"]) == [15]         # next lower low with the down trend
    assert not s["choch_bull"].any()
    assert _idx(s["trend_up"]) == [6, 7, 8, 9]
    assert _idx(s["trend_down"]) == list(range(10, 16))
    assert [seg[:4] for seg in out.segments] == [(2, 6, 12.1, "BOS"), (4, 10, 9.9, "CHoCH"), (11, 15, 7.9, "BOS")]


def test_structure_swing_not_known_before_confirmation():
    """A close above the swing high BEFORE the swing is confirmed is not a break."""
    o, h, l, c = _path([10, 11, 12, 11, 12.5, 11, 10])
    s = smc.structure(h, l, c, swing_len=2).signals
    # swing high 12.1 at bar 2 is only confirmed at bar 4 - but bar 4 (12.6 high) breaks the
    # "right side" condition, so bar 2 is never a swing at all and nothing breaks
    assert not s["break_bull"].any()


SWEEP_ROWS = [
    (10.0, 10.5, 9.8, 10.2),
    (10.2, 10.4, 9.6, 9.9),
    (9.9, 10.2, 9.0, 9.5),      # swing low 9.0 (confirmed at bar 4)
    (9.5, 10.0, 9.4, 9.8),
    (9.8, 10.1, 9.5, 9.9),
    (9.9, 9.9, 8.8, 9.3),       # wick below 9.0, close back above -> sweep_low
    (9.3, 9.4, 8.5, 8.6),       # level already used: nothing
]


def test_liquidity_sweep():
    o, h, l, c = _arr(SWEEP_ROWS)
    out = smc.liquidity_sweeps(h, l, c, swing_len=2)
    assert _idx(out.signals["sweep_low"]) == [5]
    assert not out.signals["sweep_high"].any()


def test_close_beyond_swing_is_a_break_not_a_sweep():
    rows = list(SWEEP_ROWS)
    rows[5] = (9.9, 9.9, 8.8, 8.9)
    o, h, l, c = _arr(rows)
    assert not smc.liquidity_sweeps(h, l, c, swing_len=2).signals["sweep_low"].any()
