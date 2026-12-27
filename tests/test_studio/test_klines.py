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
def src(lab_env, monkeypatch):
    monkeypatch.setattr(klines, "NO_CACHE_AFTER_CLOSE_S", 0)     # tests may run right after a close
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


def test_one_request_for_up_to_1499_closed_bars(src):
    df = src.klines("SOLUSDT", "1h", 1499)
    assert len(df) == 1499 and [c["limit"] for c in src._ex.kline_calls] == [1500]


def test_concurrent_cache_writes_never_corrupt_the_file(src):
    import threading
    errors = []

    def worker(i):
        try:
            for _ in range(15):
                src._write_cache("SOLUSDT", "4h", src._fetch_recent("SOLUSDT", "4h", 300 + i, None))
                got = src._read_cache("SOLUSDT", "4h", 100)
                assert got is None or len(got) == 100
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    assert len(src._read_cache("SOLUSDT", "4h", 100)) == 100
    leftovers = [p.name for p in src._cache_path("SOLUSDT", "4h").parent.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []


def test_corrupt_cache_file_is_dropped_and_refetched(src):
    p = src._cache_path("SOLUSDT", "4h")
    p.write_bytes(b"PK\x03\x04 definitely not a zip")
    df = src.klines("SOLUSDT", "4h", 200)
    assert len(df) == 200 and len(src._ex.kline_calls) == 1
    assert src._read_cache("SOLUSDT", "4h", 200) is not None        # rewritten cleanly


def test_bar_close_grace_and_no_cache_right_after_close(src, monkeypatch):
    s = TF_SECONDS["1h"]
    t0 = 1_800_000_000 // s * s
    df = pd.DataFrame({"t": [t0 - s, t0], "o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0, "v": 1.0})
    assert list(klines.drop_forming(df, "1h", now=t0 + s + 5)["t"]) == [t0 - s]       # closed 5 s ago: not yet
    assert list(klines.drop_forming(df, "1h", now=t0 + s + 10)["t"]) == [t0 - s, t0]
    assert klines.last_closed_open("1h", now=t0 + s + 5) == t0 - s
    assert klines.last_closed_open("1h", now=t0 + s + 10) == t0
    monkeypatch.setattr(klines, "NO_CACHE_AFTER_CLOSE_S", 30)
    assert klines._fresh_close("1h", now=t0 + s + 20) is True
    assert klines._fresh_close("1h", now=t0 + s + 45) is False
    monkeypatch.setattr(klines, "_fresh_close", lambda tf, now=None: True)
    src.klines("SOLUSDT", "1h", 50)
    assert not src._cache_path("SOLUSDT", "1h").exists()


def test_weekly_bars_are_monday_aligned():
    t = klines.last_closed_open("1w", now=1_767_225_600 + 3 * 86400)   # Thu 2026-01-01 + 3 days
    assert time.gmtime(t).tm_wday == 0 and time.gmtime(t).tm_hour == 0


def test_background_lane_leaves_room_for_interactive_calls(lab_env, tmp_path):
    p = tmp_path / "w.json"
    klines.set_lane("background")
    try:
        for _ in range(20):
            klines.acquire_weight(10, path=p)                          # 200: the background cap
        with pytest.raises(klines.Busy):
            klines.acquire_weight(10, deadline=time.monotonic() + 0.2, path=p)
    finally:
        klines.set_lane("interactive")
    klines.acquire_weight(40, deadline=time.monotonic() + 0.2, path=p)   # a /run still fits
    klines.acquire_weight(60, deadline=time.monotonic() + 0.2, path=p)
    with pytest.raises(klines.Busy):
        klines.acquire_weight(1, deadline=time.monotonic() + 0.2, path=p)


def test_universe_honours_deadline_and_serves_stale_cache(src, monkeypatch):
    src.universe()
    monkeypatch.setattr(klines, "UNIVERSE_TTL_S", 0)                   # cache now "expired"
    assert src.cached_universe() is None
    def busy(*a, **k):
        raise klines.Busy("ramai")
    monkeypatch.setattr(klines, "acquire_weight", busy)
    stale = src.universe(deadline=time.monotonic() + 0.1)
    assert [s["symbol"] for s in stale["symbols"]] == ["ETHUSDT", "BTCUSDT", "ABCUSDT"]
