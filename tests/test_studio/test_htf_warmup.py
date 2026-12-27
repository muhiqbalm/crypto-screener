"""Higher-TF bars fetched separately, warm-up seeding and the 'indicator not formed' warning."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.studio import engine, indicators as ind
from src.studio.blocks import TF_SECONDS, Ctx, htf_align, htf_bars_needed
from src.studio.spec import normalize

from .conftest import FakeSource, make_df

HTF_SPEC = {"direction": "long",
            "entry_long": [{"block": "ema_cross", "signal": "fast_above"}],
            "filters_long": [{"block": "htf_ema", "signal": "above", "params": {"htf": "1d", "length": 50}}]}


def test_htf_bar_is_used_only_from_the_chart_bar_that_closes_with_it():
    H, s = TF_SECONDS["4h"], TF_SECONDS["1h"]
    day0 = 1_800_000_000 // H * H
    htf_t = np.array([day0, day0 + H, day0 + 2 * H])
    htf_c = np.array([10.0, 20.0, 30.0])
    t = day0 + H + np.arange(8) * s               # chart bars inside the 2nd and 3rd 4h bars
    v = htf_align(t, "1h", htf_t, htf_c, "4h", 1)  # EMA(1) == the close itself
    # 1h bars opening at +0h..+2h of the 2nd 4h bar still only see the 1st 4h bar
    assert list(v[:3]) == [10.0, 10.0, 10.0]
    assert v[3] == 20.0                            # this 1h bar closes exactly when the 2nd 4h bar does
    assert list(v[4:7]) == [20.0, 20.0, 20.0] and v[7] == 30.0


def test_long_htf_ema_is_valid_on_a_long_15m_chart():
    """15m x 3000 bars with EMA 50 on 1D: the old resampling left the filter invalid everywhere."""
    src = FakeSource()
    spec = normalize(HTF_SPEC, "15m")
    ctx = engine.load_ctx(src, "ETHUSDT", "15m", 3000, spec)
    assert "1d" in ctx.htf and len(ctx.htf["1d"]) == htf_bars_needed(spec["filters_long"][0]["params"], "15m", ctx.n)
    p = engine.run_payload(ctx, spec, "ETHUSDT", 3000)
    assert not any("belum terbentuk" in w for w in p["warnings"]), p["warnings"]
    ev = engine.evaluate(ctx, spec, 3000)
    res = ev.results[("htf_ema", tuple(sorted(spec["filters_long"][0]["params"].items())))]
    assert res.valid[ev.display_start:].all()
    fetched = {(sym, tf): n for sym, tf, n in src.calls}
    assert fetched[("ETHUSDT", "1d")] <= 3 * 50 + 40    # cheap: one small page


def test_warning_when_an_indicator_is_undefined_on_many_shown_bars():
    spec = normalize(HTF_SPEC, "15m")
    ctx = Ctx.from_df(make_df(1200, "15m", seed=3), "15m")          # no higher-TF bars: resample fallback
    p = engine.run_payload(ctx, spec, "ETHUSDT", 1000)
    assert any("EMA timeframe besar belum terbentuk" in w for w in p["warnings"]), p["warnings"]


def test_ema_rma_seeded_with_sma_like_tradingview():
    x = np.array([1, 2, 3, 4, 5, 6], dtype=float)
    e = ind.ema(x, 3)
    assert np.isnan(e[:2]).all() and e[2] == pytest.approx(2.0)          # SMA(1,2,3)
    assert e[3] == pytest.approx(0.5 * 4 + 0.5 * 2.0)
    r = ind.rma(x, 3)
    assert r[2] == pytest.approx(2.0) and r[3] == pytest.approx(4 / 3 + 2.0 * 2 / 3)


def test_history_start_barely_moves_signals_after_the_warmup():
    """With the SMA seed and >= 3x length of warm-up, starting the data later changes EMA 200 by < 0.5%."""
    c = make_df(2000, "4h", seed=8)["c"].to_numpy()
    full = ind.ema(c, 200)
    late = ind.ema(c[400:], 200)
    k = 400 + 3 * 200                             # 3 x 200 bars after the later start
    rel = np.abs(late[k - 400:] - full[k:]) / full[k:]
    assert rel.max() < 0.005


def test_warmup_is_three_times_the_longest_length():
    spec = normalize({"entry_long": [{"block": "ema_trend", "signal": "above", "params": {"length": 200}}],
                      "direction": "long"}, "4h")
    assert engine.warmup_bars(spec, "4h") == 600
