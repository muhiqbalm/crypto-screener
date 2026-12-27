"""Kline source with a fake ccxt exchange: closed bars, paging, cache, throttle, universe. No network."""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from src.studio import klines
from src.studio.blocks import TF_SECONDS


class FakeEx:
    def __init__(self):
        self.kline_calls: list[dict] = []
        self.info_calls = 0
        self.ticker_calls = 0

    def fapiPublicGetKlines(self, params):
        self.kline_calls.append(dict(params))
        if params["symbol"] == "BADUSDT":
            raise Exception('binanceusdm {"code":-1121,"msg":"Invalid symbol."}')
        s = TF_SECONDS[params["interval"]]
        forming = int(time.time() // s) * s
        end = forming if "endTime" not in params else (params["endTime"] // 1000) // s * s
        n = params["limit"]
        ts = [end - (n - 1 - i) * s for i in range(n)]
        return [[t * 1000, "1", "2", "0.5", str(1 + i * 1e-3), "10"] for i, t in enumerate(ts)]

    def fapiPublicGetExchangeInfo(self):
        self.info_calls += 1
        return {"symbols": [
            {"symbol": "BTCUSDT", "status": "TRADING", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
            {"symbol": "ETHUSDT", "status": "TRADING", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
            {"symbol": "ABCUSDT", "status": "TRADING", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
            {"symbol": "OLDUSDT", "status": "SETTLING", "quoteAsset": "USDT", "contractType": "PERPETUAL"},
            {"symbol": "BTCUSDC", "status": "TRADING", "quoteAsset": "USDC", "contractType": "PERPETUAL"},
            {"symbol": "BTCUSDT_261225", "status": "TRADING", "quoteAsset": "USDT", "contractType": "CURRENT_QUARTER"},
        ]}

    def fapiPublicGetTicker24hr(self):
        self.ticker_calls += 1
        return [{"symbol": "BTCUSDT", "quoteVolume": "5e9"}, {"symbol": "ETHUSDT", "quoteVolume": "9e9"},
                {"symbol": "ABCUSDT", "quoteVolume": "1e6"}, {"symbol": "OLDUSDT", "quoteVolume": "1e12"}]


@pytest.fixture
def src(lab_env):
    s = klines.BinanceSource()
    s._ex = FakeEx()
    return s


def test_closed_bars_only_and_paging(src):
    df = src.klines("SOLUSDT", "4h", 3000)
    assert len(df) == 3000
    assert int(df["t"].iloc[-1]) == klines.last_closed_open("4h")
    assert (np.diff(df["t"].to_numpy()) == 14400).all()
    limits = [c["limit"] for c in src._ex.kline_calls]
    assert limits == [1500, 1500, 1]                     # 3000 closed + the dropped forming bar
    assert "endTime" in src._ex.kline_calls[1]


def test_cache_until_next_bar_close(src, monkeypatch):
    src.klines("SOLUSDT", "1h", 500)
    n = len(src._ex.kline_calls)
    again = src.klines("SOLUSDT", "1h", 300)
    assert len(src._ex.kline_calls) == n and len(again) == 300
    real = klines.last_closed_open
    monkeypatch.setattr(klines, "last_closed_open", lambda tf, now=None: real(tf, now) + TF_SECONDS[tf])
    src.klines("SOLUSDT", "1h", 300)
    assert len(src._ex.kline_calls) > n                  # a newer bar closed -> refetch


def test_unknown_symbol(src):
    with pytest.raises(klines.UnknownSymbol) as e:
        src.klines("BADUSDT", "4h", 300)
    assert "tidak ada" in str(e.value)


def test_universe_filters_sorts_and_caches(src):
    u = src.universe()
    assert [s["symbol"] for s in u["symbols"]] == ["ETHUSDT", "BTCUSDT", "ABCUSDT"]
    assert u["symbols"][1]["in_bmtm29"] is True and u["symbols"][2]["in_bmtm29"] is False
    src.universe()
    assert src._ex.info_calls == 1 and src._ex.ticker_calls == 1


def test_weight_throttle_blocks_then_raises_busy(lab_env, tmp_path):
    p = tmp_path / "w.json"
    klines.acquire_weight(10, budget=20, path=p)
    klines.acquire_weight(10, budget=20, path=p)
    t0 = time.monotonic()
    with pytest.raises(klines.Busy) as e:
        klines.acquire_weight(5, deadline=time.monotonic() + 0.2, budget=20, path=p)
    assert time.monotonic() - t0 < 1.0 and "ramai" in str(e.value)


def test_kline_weights():
    assert [klines.kline_weight(x) for x in (50, 300, 1000, 1500)] == [1, 2, 5, 10]


def test_reuses_lab_parquet_cache_and_fetches_only_the_tail(src):
    pytest.importorskip("pyarrow")
    from src.lab import data_cache as dc
    s = TF_SECONDS["4h"]
    last = klines.last_closed_open("4h") - 3 * s           # parquet is 3 closed bars behind
    ts = pd.to_datetime([last - (999 - i) * s for i in range(1000)], unit="s", utc=True)
    df = pd.DataFrame({"timestamp": ts, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 3.0})
    dc._save(df, dc.ohlcv_path("BTCUSDT", "4h"))
    out = src.klines("BTCUSDT", "4h", 600)
    assert len(out) == 600 and int(out["t"].iloc[-1]) == klines.last_closed_open("4h")
    assert [c["limit"] for c in src._ex.kline_calls] == [4]   # 3 missing + the forming bar
    assert out["c"].iloc[-4] == 1.5                           # older bars came from the parquet
