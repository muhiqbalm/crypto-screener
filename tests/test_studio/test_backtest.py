"""Backtester execution rules: next-open fill, fees both sides, SL first, one position."""
from __future__ import annotations

import numpy as np
import pytest

from src.studio import backtest as bt
from src.studio import engine
from src.studio.spec import normalize

from .conftest import make_ctx

N = 12
COSTS = {"fee_bps": 10.0, "slippage_bps": 5.0}
FEE, SLIP = 0.001, 0.0005


def _bars(n=N, px=100.0):
    o = np.full(n, px)
    return o.copy(), o + 0.5, o - 0.5, o.copy()        # o, h, l, c (flat, tight range)


def _sig(n=N, at=()):
    s = np.zeros(n, dtype=bool)
    s[list(at)] = True
    return s


def _run(o, h, l, c, long_at=(), short_at=(), sl=("percent", 2.0), tp=("percent", 4.0), opposite=True,
         max_bars=None, costs=COSTS, start=1):
    ex = {"sl": {"type": sl[0], "value": sl[1]},
          "tp": {"type": tp[0], "value": tp[1]} if tp else {"type": "none", "value": None},
          "opposite_signal": opposite, "max_bars": max_bars}
    n = len(c)
    le, se = _sig(n, long_at), _sig(n, short_at)
    nan = np.full(n, np.nan)
    trades, eq, worst = bt.run(o, h, l, c, le, se, le, se, ex, costs, np.ones(n), nan, nan, start)
    _run.worst = worst
    return trades, eq


def test_fill_at_next_open_plus_slippage_and_fees_both_sides():
    o, h, l, c = _bars()
    o[3] = 101.0                                         # signal on bar 2 -> fill at bar 3's open
    h[6] = 106.0                                         # TP (entry * 1.04) reached on bar 6
    trades, eq = _run(o, h, l, c, long_at=[2])
    tr = trades[0]
    entry = 101.0 * (1 + SLIP)
    assert tr.entry_i == 3 and tr.entry_price == pytest.approx(entry)
    assert tr.exit_reason == "tp" and tr.exit_i == 6
    tp = entry * 1.04
    assert tr.exit_price == pytest.approx(tp)            # limit target: no slippage
    assert tr.pnl_frac == pytest.approx((tp - entry) / entry - FEE * (1 + tp / entry))
    assert eq[2] == 100.0 and eq[-1] == pytest.approx(100 * (1 + tr.pnl_frac))


def test_stop_loss_first_when_both_hit_in_one_bar():
    o, h, l, c = _bars()
    h[5], l[5] = 110.0, 90.0                             # SL and TP both inside bar 5
    trades, _ = _run(o, h, l, c, long_at=[2])
    tr = trades[0]
    sl = 100.0 * (1 + SLIP) * 0.98
    assert tr.exit_reason == "sl" and tr.exit_i == 5
    assert tr.exit_price == pytest.approx(sl * (1 - SLIP))
    assert tr.r_multiple == pytest.approx(-1.0, abs=0.15)


def test_gap_through_stop_fills_at_open():
    o, h, l, c = _bars()
    o[6], h[6], l[6], c[6] = 90.0, 91.0, 89.0, 90.0
    trades, _ = _run(o, h, l, c, long_at=[2])
    assert trades[0].exit_reason == "sl" and trades[0].exit_price == pytest.approx(90.0 * (1 - SLIP))


def test_short_side_mirrors():
    o, h, l, c = _bars()
    l[7] = 95.0
    trades, _ = _run(o, h, l, c, short_at=[2])
    tr = trades[0]
    entry = 100.0 * (1 - SLIP)
    assert tr.side == -1 and tr.entry_price == pytest.approx(entry)
    assert tr.exit_reason == "tp" and tr.exit_price == pytest.approx(entry * 0.96)
    assert tr.pnl_frac > 0


def test_one_position_at_a_time_and_opposite_signal_reverses():
    o, h, l, c = _bars()
    trades, _ = _run(o, h, l, c, long_at=[2, 3, 4], short_at=[6], sl=("percent", 20.0), tp=None)
    assert [t.side for t in trades] == [1, -1]
    assert trades[0].entry_i == 3 and trades[0].exit_i == 7 and trades[0].exit_reason == "opposite"
    assert trades[0].exit_price == pytest.approx(100.0 * (1 - SLIP))
    assert trades[1].entry_i == 7 and trades[1].exit_reason == "end" and trades[1].exit_i == N - 1


def test_opposite_signal_ignored_when_disabled():
    o, h, l, c = _bars()
    trades, _ = _run(o, h, l, c, long_at=[2], short_at=[6], sl=("percent", 20.0), tp=None, opposite=False)
    assert len(trades) == 1 and trades[0].exit_reason == "end"


def test_max_bars_exit_at_next_open():
    o, h, l, c = _bars()
    trades, _ = _run(o, h, l, c, long_at=[2], sl=("percent", 20.0), tp=None, max_bars=3)
    tr = trades[0]
    assert (tr.entry_i, tr.exit_i, tr.exit_reason) == (3, 6, "max_bars")


def test_signal_on_last_bar_does_not_trade():
    o, h, l, c = _bars()
    trades, eq = _run(o, h, l, c, long_at=[N - 1])
    assert trades == [] and (eq == 100.0).all()


def test_future_bars_do_not_change_the_entry():
    o, h, l, c = _bars()
    t1, _ = _run(o, h, l, c, long_at=[2], sl=("percent", 20.0), tp=None)
    o2, h2, l2, c2 = o.copy(), h.copy(), l.copy(), c.copy()
    c2[2:] += 3.0                                        # change everything from the signal bar's close on...
    o2[4:] += 3.0                                        # ...but not the fill bar's open
    t2, _ = _run(o2, h2, l2, c2, long_at=[2], sl=("percent", 20.0), tp=None)
    assert t1[0].entry_i == t2[0].entry_i == 3 and t1[0].entry_price == t2[0].entry_price


def test_no_slippage_no_fee_gives_raw_return():
    o, h, l, c = _bars()
    h[5] = 104.5
    trades, _ = _run(o, h, l, c, long_at=[2], costs={"fee_bps": 0, "slippage_bps": 0})
    assert trades[0].pnl_frac == pytest.approx(0.04)


def test_stats_and_engine_payload_shape():
    ctx = make_ctx(800, "4h", seed=5)
    spec = normalize({"entry_long": [{"block": "ema_cross", "signal": "cross_up"}],
                      "entry_short": [{"block": "ema_cross", "signal": "cross_down"}]}, "4h")
    p = engine.run_payload(ctx, spec, "ETHUSDT", 600)
    assert len(p["candles"]) == 600 and len(p["equity"]) == 600
    assert p["equity"][0]["v"] == 100.0
    st = p["stats"]
    assert st["bars"] == 600 and st["from_t"] == p["candles"][0]["t"] and st["to_t"] == p["candles"][-1]["t"]
    assert st["trades"] == len(p["trades"]) > 0
    for t in p["trades"]:
        assert t["exit_reason"] in ("tp", "sl", "opposite", "max_bars", "end")
        assert t["entry_t"] >= st["from_t"]
    kinds = {m["kind"] for m in p["overlays"]["markers"]}
    assert kinds <= {"entry_long", "entry_short", "exit_tp", "exit_sl", "exit_other"}
    assert {ln["id"] for ln in p["overlays"]["lines"]} == {"ema_cross:9,21:fast", "ema_cross:9,21:slow"}
    assert any("trade" in w for w in p["warnings"]) or st["trades"] >= 30


def test_warnings_for_few_trades_and_short_sample():
    ctx = make_ctx(260, "4h", seed=9)
    spec = normalize({"direction": "long", "entry_long": [{"block": "donchian_breakout", "signal": "break_up"}]}, "4h")
    p = engine.run_payload(ctx, spec, "ETHUSDT", 220)
    w = " ".join(p["warnings"])
    assert "minimal 30" in w or "Tidak ada trade" in w
    assert "Sampel pendek" in w


def test_swing_stop_beyond_last_confirmed_swing_with_atr_buffer_and_fallback():
    ex = {"sl": {"type": "swing", "value": 0.5}, "tp": {"type": "rr", "value": 2.0},
          "opposite_signal": True, "max_bars": None}
    atr = np.full(5, 2.0)
    lows, highs = np.full(5, 95.0), np.full(5, 110.0)
    sl, tp = bt._stops(1, 100.0, 2, ex, atr, lows, highs)
    assert sl == pytest.approx(94.0) and tp == pytest.approx(112.0)       # 95 - 0.5 x 2, target 2R
    sl, _ = bt._stops(-1, 100.0, 2, ex, atr, lows, highs)
    assert sl == pytest.approx(111.0)
    sl, _ = bt._stops(1, 90.0, 2, ex, atr, lows, highs)                  # swing above entry -> 1.5 ATR
    assert sl == pytest.approx(87.0)


def test_max_drawdown_includes_intrabar_adverse_move():
    o, h, l, c = _bars()
    l[5] = 98.5                                          # dips 1.5% inside bar 5, closes flat
    trades, eq = _run(o, h, l, c, long_at=[2], sl=("percent", 5.0), tp=None)
    worst = _run.worst
    st_close = bt.stats(trades, eq, 0)
    st = bt.stats(trades, eq, 0, worst)
    assert st_close["max_drawdown_pct"] < 0.5
    assert st["max_drawdown_pct"] == pytest.approx((100 - worst[5]) / 100 * 100, abs=0.01)
    assert st["max_drawdown_pct"] > 1.5


def test_drawdown_on_stop_bar_uses_the_stop_fill_not_the_low():
    o, h, l, c = _bars()
    l[5] = 80.0                                          # stop at -2% is hit; the low is far below
    trades, eq = _run(o, h, l, c, long_at=[2])
    st = bt.stats(trades, eq, 0, _run.worst)
    assert trades[0].exit_reason == "sl"
    assert st["max_drawdown_pct"] == pytest.approx(-trades[0].pnl_frac * 100, abs=0.01)
