"""Non-repainting: signals on data truncated at bar k == full-data signals up to k, for every block."""
from __future__ import annotations

import numpy as np
import pytest

from src.studio import engine
from src.studio.blocks import BLOCKS, Ctx
from src.studio.presets import presets
from src.studio.spec import normalize

from .conftest import make_df

VARIANTS = {
    "order_block": [{}, {"mitigation": "wick", "swing_len": 3, "displacement_atr": 0.0}],
    "fvg": [{}, {"entry_at": "mid", "mitigation": "close", "min_gap_atr": 0.0}],
    "market_structure": [{}, {"break_on": "wick", "swing_len": 3}],
    "liquidity_sweep": [{}, {"swing_len": 3}],
    "ema_cross": [{}, {"fast": 5, "slow": 50}],
    "ema_trend": [{}, {"length": 20}],
    "supertrend": [{}, {"atr_len": 7, "mult": 2.0}],
    "adx": [{}, {"length": 7, "threshold": 20.0}],
    "donchian_breakout": [{}, {"length": 10}],
    "htf_ema": [{"htf": "4h", "length": 20}, {"htf": "1d", "length": 5}],
    "rsi": [{}, {"length": 7, "lower": 40.0, "upper": 60.0}],
    "macd": [{}, {"fast": 5, "slow": 13, "signal": 4}],
    "bollinger": [{}, {"length": 10, "mult": 1.5}],
    "atr_filter": [{}, {"min_pct": 0.8, "max_pct": 2.0}],
    "volume_spike": [{}, {"length": 10, "mult": 1.5}],
}
N = 700
KS = sorted(set(np.linspace(30, N - 1, 28).astype(int).tolist() + [N - 2, N - 1]))


def test_every_block_has_variants():
    assert set(VARIANTS) == set(BLOCKS)


@pytest.mark.parametrize("bid", sorted(BLOCKS))
def test_block_signals_do_not_repaint(bid):
    tf = "1h"                      # 1h so htf_ema can use 4h and 1d
    df = make_df(N, tf, seed=7)
    full_ctx = Ctx.from_df(df, tf)
    block = BLOCKS[bid]
    for over in VARIANTS[bid]:
        p = {**block.defaults(), **over}
        full = block.compute(full_ctx, p).signals
        assert any(v.any() for v in full.values()), f"{bid} {over}: no signal at all on test data"
        for k in KS:
            part = block.compute(Ctx.from_df(df.iloc[:k].reset_index(drop=True), tf), p).signals
            for sid, arr in full.items():
                assert part[sid].dtype == bool
                np.testing.assert_array_equal(part[sid], arr[:k], err_msg=f"{bid}.{sid} {over} repaints at k={k}")


@pytest.mark.parametrize("preset", presets(), ids=lambda p: p["id"])
def test_preset_entries_and_signal_now_do_not_repaint(preset):
    tf = "4h"
    df = make_df(N, tf, seed=3)
    spec = normalize(preset["strategy"], tf)
    full = engine.evaluate(Ctx.from_df(df, tf), spec)
    for k in KS[::3]:
        ev = engine.evaluate(Ctx.from_df(df.iloc[:k].reset_index(drop=True), tf), spec)
        np.testing.assert_array_equal(ev.long_raw, full.long_raw[:k])
        np.testing.assert_array_equal(ev.short_raw, full.short_raw[:k])
        now = engine.signal_now(ev)
        last = k - 1
        if full.long_entry[last] or full.short_entry[last]:
            assert now is not None and now["t"] == int(df["t"].iloc[last])
        else:
            assert now is None


def test_htf_ema_uses_closed_higher_bars_only():
    """On a 1h chart the 4h EMA may only change on the bar that closes a 4h bar."""
    from src.studio.blocks import htf_series
    df = make_df(200, "1h", seed=2)
    s = htf_series(df["t"].to_numpy(), df["c"].to_numpy(), "1h", "4h", 3)
    t = df["t"].to_numpy()
    changed = np.flatnonzero(np.nan_to_num(np.diff(s), nan=1.0) != 0) + 1
    for i in changed:
        if not np.isnan(s[i]):
            assert (t[i] + 3600) % 14400 == 0, "value changed on a bar that does not close a 4h bar"
