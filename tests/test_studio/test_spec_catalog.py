"""StrategySpec validation (Indonesian errors), catalog shape and presets."""
from __future__ import annotations

import pytest

from src.studio.blocks import BLOCKS, CATEGORIES
from src.studio.catalog import catalog
from src.studio.presets import presets
from src.studio.spec import SpecError, normalize, used_blocks

from .conftest import make_ctx

BASE = {"entry_long": [{"block": "order_block", "signal": "bull_retest", "params": {"swing_len": 5}}],
        "entry_short": [{"block": "order_block", "signal": "bear_retest"}]}


def _err(spec, tf="4h") -> str:
    with pytest.raises(SpecError) as e:
        normalize(spec, tf)
    return str(e.value)


def test_defaults_filled_and_exit_costs_defaulted():
    s = normalize(BASE, "4h")
    assert s["direction"] == "both"
    assert s["entry_long"][0]["params"] == {"swing_len": 5, "displacement_atr": 0.7, "mitigation": "close"}
    assert s["exit"] == {"sl": {"type": "atr", "value": 1.5}, "tp": {"type": "rr", "value": 2.0},
                         "opposite_signal": True, "max_bars": None}
    assert s["costs"] == {"fee_bps": 5.0, "slippage_bps": 2.0}
    assert used_blocks(s) == [("order_block", s["entry_long"][0]["params"])]


@pytest.mark.parametrize("spec,needle", [
    ({**BASE, "entry_long": [{"block": "nope", "signal": "x"}]}, "blok 'nope' tidak dikenal"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "nope"}]}, "sinyal 'nope' tidak dikenal"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "bull_retest", "params": {"foo": 1}}]},
     "parameter tidak dikenal: foo"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "bull_retest", "params": {"swing_len": 99}}]},
     "harus di antara 2 dan 30"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "bull_retest", "params": {"swing_len": 2.5}}]},
     "bilangan bulat"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "bull_retest", "params": {"mitigation": "x"}}]},
     "harus salah satu dari: wick, close"),
    ({**BASE, "entry_long": [{"block": "order_block", "signal": "bear_retest"}]}, "tidak bisa dipakai di sisi long"),
    ({**BASE, "entry_long": [{"block": "adx", "signal": "strong"}]}, "hanya bisa dipakai sebagai filter"),
    ({**BASE, "entry_long": []}, "belum diisi"),
    ({**BASE, "direction": "sideways"}, "direction"),
    ({**BASE, "exit": {"sl": {"type": "x", "value": 1}}}, "Stop loss"),
    ({**BASE, "exit": {"tp": {"type": "rr", "value": 0}}}, "Take profit"),
    ({**BASE, "exit": {"max_bars": 0}}, "max_bars"),
    ({**BASE, "costs": {"fee_bps": -1}}, "Fee"),
    ({**BASE, "hello": 1}, "kolom tidak dikenal"),
    ({**BASE, "filters_long": [{"block": "ema_cross", "signal": "fast_above", "params": {"fast": 30, "slow": 20}}]},
     "EMA cepat harus lebih kecil"),
    ({**BASE, "filters_long": [{"block": "htf_ema", "signal": "above", "params": {"htf": "4h"}}]},
     "harus lebih besar dari timeframe chart"),
    ({**BASE, "entry_long": [BASE["entry_long"][0]] * 7}, "maksimal 6"),
    ("not a dict", "Strategi harus berupa objek"),
])
def test_invalid_specs_raise_indonesian_errors(spec, needle):
    assert needle in _err(spec)


def test_short_only_does_not_need_long_entries():
    s = normalize({"direction": "short", "entry_short": [{"block": "rsi", "signal": "cross_down_upper"}]}, "1h")
    assert s["entry_long"] == []


def test_any_side_filter_allowed_on_both_sides():
    s = normalize({**BASE, "filters_long": [{"block": "adx", "signal": "strong"}],
                   "filters_short": [{"block": "adx", "signal": "strong"}]}, "4h")
    assert s["filters_short"][0]["block"] == "adx"


def test_catalog_shape_matches_contract():
    cat = catalog()
    assert cat["timeframes"] == ["15m", "1h", "4h", "1d"]
    ids = [b["id"] for b in cat["blocks"]]
    for need in ("order_block", "fvg", "market_structure", "liquidity_sweep", "ema_cross", "ema_trend",
                 "supertrend", "adx", "donchian_breakout", "htf_ema", "rsi", "macd", "bollinger",
                 "atr_filter", "volume_spike"):
        assert need in ids
    for b in cat["blocks"]:
        assert b["category"] in CATEGORIES
        assert b["overlay"] in ("price", "pane", None)
        assert set(b["roles"]) <= {"entry", "filter"} and b["roles"]
        assert b["name"] and b["description"]
        for p in b["params"]:
            assert p["type"] in ("int", "float", "bool", "choice")
            if p["type"] in ("int", "float"):
                assert p["min"] <= p["default"] <= p["max"] and p["step"] > 0
            if p["type"] == "choice":
                assert p["default"] in p["choices"]
        for s in b["signals"]:
            assert s["side"] in ("long", "short", "any") and s["label"]


def test_presets_valid_and_produce_signals():
    ps = presets()
    assert len(ps) == 8
    assert len({p["id"] for p in ps}) == 8
    from src.studio import engine
    ctx = make_ctx(1500, "4h", seed=11)
    for p in ps:
        assert p["name"] and p["description"]
        assert normalize(p["strategy"], "4h") == p["strategy"]          # already normalised
        ev = engine.evaluate(ctx, p["strategy"])
        assert (ev.long_raw | ev.short_raw).any(), p["id"]


def test_every_block_signal_reachable_from_catalog():
    for b in BLOCKS.values():
        res = b.compute(make_ctx(400, "1h", seed=4), {**b.defaults(), **({"htf": "4h"} if b.id == "htf_ema" else {})})
        assert set(res.signals) == {s.id for s in b.signals}, b.id
