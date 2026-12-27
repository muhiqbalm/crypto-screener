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


def make_regime_df(n: int = 400, tf: str = "1h", seed: int = 1, gaps: bool = False,
                   end_t: int | None = None) -> pd.DataFrame:
    """Up / down / up / down trend regimes (so long EMAs are crossed both ways after their
    warm-up), volatility bursts, volume spikes and, with ``gaps``, opens away from the prior close."""
    rng = np.random.default_rng(seed)
    drift = np.empty(n)
    q = n // 4
    drift[:q], drift[q:2 * q], drift[2 * q:3 * q], drift[3 * q:] = 0.004, -0.006, 0.007, -0.007
    vol = np.where((np.arange(n) // 25) % 3 == 0, 0.02, 0.008)
    wave = 0.06 * np.sin(2 * np.pi * np.arange(n) / 48.0)        # swings: retests, sweeps, reversals
    c = 100 * np.exp(np.cumsum(drift + rng.normal(0, 1, n) * vol) + wave)
    o = np.concatenate([[100.0], c[:-1]])
    if gaps:
        o = o * np.exp(rng.normal(0, 0.006, n))
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.006, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.006, n)))
    v = rng.lognormal(10, 0.6, n) * np.where(rng.random(n) < 0.05, 4.0, 1.0)
    s = TF_SECONDS[tf]
    last = end_t if end_t is not None else 1_700_000_000 // 604800 * 604800 + 4 * 86400 + n * s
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

    def cached_universe(self, max_age_s: float | None = None) -> dict | None:
        return self._uni()

    def universe(self, deadline=None) -> dict:
        return self._uni()

    def _uni(self) -> dict:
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
