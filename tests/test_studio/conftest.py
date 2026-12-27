"""Studio fixtures: isolated lab.db, synthetic candles and a fake kline source (never the network)."""
from __future__ import annotations

import time

import numpy as np
import pandas as pd
import pytest

from src.lab import settings as lab_settings
from src.studio import klines
from src.studio.blocks import TF_SECONDS, Ctx


def make_df(n: int = 600, tf: str = "4h", seed: int = 1, end_t: int | None = None) -> pd.DataFrame:
    """Random-walk candles ending at ``end_t`` (default: the last closed bar)."""
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.012, n)))
    o = np.concatenate([[100.0], c[:-1]])
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.005, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.005, n)))
    v = rng.lognormal(10, 0.6, n)
    s = TF_SECONDS[tf]
    last = end_t if end_t is not None else klines.last_closed_open(tf)
    t = last - (n - 1 - np.arange(n)) * s
    return pd.DataFrame({"t": t.astype(np.int64), "o": o, "h": h, "l": l, "c": c, "v": v})


def make_ctx(n: int = 600, tf: str = "4h", seed: int = 1) -> Ctx:
    return Ctx.from_df(make_df(n, tf, seed), tf)


class FakeSource:
    """Deterministic in-memory source. ``short`` symbols return only 120 bars."""

    def __init__(self, symbols=None, short=(), delay: float = 0.0, on_klines=None):
        self.symbols = symbols or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "NEWUSDT"]
        self.short = set(short)
        self.delay = delay
        self.on_klines = on_klines
        self.calls: list[tuple] = []

    def universe(self) -> dict:
        return {"updated_at": int(time.time()), "symbols": [
            {"symbol": s, "quote_volume_24h": float(1e9 / (i + 1)), "in_bmtm29": s in klines.BMTM29_DEFAULT}
            for i, s in enumerate(self.symbols)]}

    def klines(self, symbol, timeframe, bars, deadline=None):
        self.calls.append((symbol, timeframe, bars))
        if self.on_klines:
            self.on_klines(symbol)
        if self.delay:
            time.sleep(self.delay)
        if symbol not in self.symbols:
            raise klines.UnknownSymbol(f"Simbol {symbol} tidak ada di Binance USD-M.")
        n = 120 if symbol in self.short else bars
        return make_df(n, timeframe, seed=sum(map(ord, symbol)))


@pytest.fixture
def lab_env(tmp_path, monkeypatch):
    monkeypatch.setenv("LAB_DB_PATH", str(tmp_path / "lab.db"))
    monkeypatch.setenv("LAB_DATA_DIR", str(tmp_path / "cache" / "perp"))
    monkeypatch.setenv("LAB_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("LAB_ADMIN_EMAILS", "boss@bmtm.io")
    monkeypatch.setenv("TRADING_JWT_SECRET", "t" * 64)
    lab_settings.get_lab_settings.cache_clear()
    yield tmp_path
    lab_settings.get_lab_settings.cache_clear()


@pytest.fixture
def fake_source():
    src = FakeSource(short=("NEWUSDT",))
    klines.set_source(src)
    yield src
    klines.set_source(None)
