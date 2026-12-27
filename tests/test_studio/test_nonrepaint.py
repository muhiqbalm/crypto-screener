"""Non-repainting: signals on data truncated at bar k == full-data signals up to k, for every block."""
from __future__ import annotations

import numpy as np
import pytest

from src.studio import engine
from src.studio.blocks import BLOCKS, Ctx
from src.studio.presets import presets
from src.studio.spec import normalize

from src.studio.blocks import TF_SECONDS

from .conftest import make_df, make_regime_df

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
N = 400
FIXTURES = [(1, False), (2, True)]          # (seed, gapped opens)


def _htf_frames(df, tf_from: str) -> dict:
    """Separately 'fetched' higher-TF bars covering the chart range (all closed)."""
    out = {}
    for h, n in (("4h", 160), ("1d", 60)):
        out[h] = make_regime_df(n, h, seed=9, end_t=int(df["t"].iloc[-1]) // 86400 * 86400 - TF_SECONDS[h])
    return out


def test_every_block_has_variants():
    assert set(VARIANTS) == set(BLOCKS)


@pytest.mark.parametrize("bid", sorted(BLOCKS))
def test_block_signals_do_not_repaint_at_any_bar(bid):
    """Truncate at EVERY k; every signal of the block must fire somewhere on the fixtures."""
    tf = "1h"                      # 1h so htf_ema can use 4h and 1d
    block = BLOCKS[bid]
    fired = {s.id: 0 for s in block.signals}
    for seed, gaps in FIXTURES:
        df = make_regime_df(N, tf, seed=seed, gaps=gaps)
        htf = _htf_frames(df, tf) if bid == "htf_ema" else {}
        for htf_used in ([{}, htf] if htf else [{}]):
            for over in VARIANTS[bid]:
                p = {**block.defaults(), **over}
                full = block.compute(Ctx.from_df(df, tf, htf_used), p).signals
                for sid, arr in full.items():
                    fired[sid] += int(arr.sum())
                for k in range(2, N):
                    part = block.compute(Ctx.from_df(df.iloc[:k].reset_index(drop=True), tf, htf_used), p).signals
                    for sid, arr in full.items():
                        assert part[sid].dtype == bool
                        if not np.array_equal(part[sid], arr[:k]):
                            pytest.fail(f"{bid}.{sid} {over} seed={seed} htf={bool(htf_used)} repaints at k={k}")
    assert all(fired.values()), f"{bid}: signals that never fire on the fixtures: {[k for k, v in fired.items() if not v]}"


PRESET_N = 1000
PRESET_SEEDS = [(1, False), (2, True), (3, False), (4, True)]


def _closed(trades, k):
    return [(t.side, t.entry_i, t.exit_i, round(t.entry_price, 9), round(t.exit_price, 9), t.exit_reason)
            for t in trades if t.exit_i < k - 1]


@pytest.mark.parametrize("preset", presets(), ids=lambda p: p["id"])
def test_preset_signals_trades_and_equity_are_prefix_stable(preset):
    tf = "4h"
    spec = normalize(preset["strategy"], tf)
    positives = 0
    sides = {"long": 0, "short": 0}
    for seed, gaps in PRESET_SEEDS:
        df = make_regime_df(PRESET_N, tf, seed=seed, gaps=gaps)
        full = engine.evaluate(Ctx.from_df(df, tf), spec)
        sides["long"] += int(full.long_entry.sum())
        sides["short"] += int(full.short_entry.sum())
        signal_ks = set((np.flatnonzero(full.long_entry | full.short_entry) + 1).tolist())
        for k in sorted(set(range(full.start + 1, PRESET_N, 9)) | signal_ks):
            ev = engine.evaluate(Ctx.from_df(df.iloc[:k].reset_index(drop=True), tf), spec)
            np.testing.assert_array_equal(ev.long_raw, full.long_raw[:k])
            np.testing.assert_array_equal(ev.short_raw, full.short_raw[:k])
            assert _closed(ev.trades, k) == _closed(full.trades, k), f"trades differ at k={k}"
            np.testing.assert_allclose(ev.equity[:k - 1], full.equity[:k - 1], rtol=0, atol=1e-9)
            now = engine.signal_now(ev)
            last = k - 1
            if full.long_entry[last] or full.short_entry[last]:
                positives += 1
                assert now is not None, f"missing signal_now at k={k}"
                assert now["side"] == ("long" if full.long_entry[last] else "short")
                assert now["t"] == int(df["t"].iloc[last]) and now["reasons"]
                want = len(spec["entry_" + now["side"]]) + len(spec["filters_" + now["side"]])
                assert len(now["reasons"]) == want
            else:
                assert now is None
    assert positives > 0, "no positive signal_now checked"
    if preset["id"] == "ob_trend":
        assert sides["long"] and sides["short"], sides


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


@pytest.mark.parametrize("bid", sorted(b for b in BLOCKS if BLOCKS[b].overlay is not None))
def test_overlay_lines_do_not_repaint(bid):
    """/studio/overlays: every drawn line value at bar i is the same whether the data ends at k or later."""
    from src.studio.spec import normalize_overlays

    tf = "1h"
    df = make_regime_df(N, tf, seed=1)
    htf = _htf_frames(df, tf) if bid == "htf_ema" else {}
    params = {"htf": "4h", "length": 20} if bid == "htf_ema" else {}
    blocks = normalize_overlays([{"block": bid, "params": params}], tf)

    def lines_at(k: int) -> dict:
        ctx = Ctx.from_df(df.iloc[:k].reset_index(drop=True), tf, htf)
        body = engine.overlays_payload(ctx, blocks, "TESTUSDT", k)
        out = {}
        for ln in body["overlays"]["lines"]:
            if len(ln["points"]) == 2 and ln["pane"] == "price" and ln["points"][0]["v"] == ln["points"][1]["v"]:
                continue                                      # structure levels: drawn once confirmed
            out[ln["id"]] = {p["t"]: p["v"] for p in ln["points"]}
        return out

    full = lines_at(N)
    assert full or bid in ("market_structure", "liquidity_sweep", "order_block", "fvg"), f"{bid}: no lines drawn"
    for k in range(60, N, 17):
        for lid, pts in lines_at(k).items():
            ref = full.get(lid, {})
            for t, v in pts.items():
                if v is None:
                    continue
                assert ref.get(t) == v, f"{bid} line {lid} repaints at k={k}, t={t}"
