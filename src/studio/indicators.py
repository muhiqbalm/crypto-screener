"""Causal indicator math (numpy/pandas). Every value at bar i uses bars <= i only.

Warm-up values are NaN, so a comparison against them is False and no early,
half-formed signal can appear.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _seeded(x: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """Recursive average seeded with the SMA of the first ``n`` values (TradingView ta.ema /
    ta.rma). Leading NaNs are skipped; the first value is at (first valid + n - 1)."""
    x = np.asarray(x, dtype=float)
    out = np.full(len(x), np.nan)
    ok = np.flatnonzero(~np.isnan(x))
    if n < 1 or len(ok) == 0:
        return out
    f = int(ok[0])
    seed_i = f + n - 1
    if seed_i >= len(x):
        return out
    seq = x[seed_i:].copy()
    seq[0] = float(np.mean(x[f:seed_i + 1]))
    out[seed_i:] = pd.Series(seq).ewm(alpha=alpha, adjust=False).mean().to_numpy()
    return out


def ema(x: np.ndarray, n: int) -> np.ndarray:
    return _seeded(x, n, 2.0 / (n + 1))


def rma(x: np.ndarray, n: int) -> np.ndarray:
    """Wilder's moving average (TradingView ta.rma)."""
    return _seeded(x, n, 1.0 / n)


def sma(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x, dtype=float).rolling(n, min_periods=n).mean().to_numpy()


def stdev(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x, dtype=float).rolling(n, min_periods=n).std(ddof=0).to_numpy()


def true_range(h: np.ndarray, l: np.ndarray, c: np.ndarray) -> np.ndarray:
    pc = np.concatenate([[np.nan], c[:-1]])
    tr = np.nanmax(np.vstack([h - l, np.abs(h - pc), np.abs(l - pc)]), axis=0)
    return tr


def atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14) -> np.ndarray:
    return rma(true_range(h, l, c), n)


def rsi(c: np.ndarray, n: int = 14) -> np.ndarray:
    d = np.diff(c, prepend=np.nan)
    up = rma(np.where(d > 0, d, 0.0)[1:], n)
    dn = rma(np.where(d < 0, -d, 0.0)[1:], n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = up / dn
        out = np.where(dn == 0, 100.0, 100.0 - 100.0 / (1.0 + rs))
    out = np.where(np.isnan(up) | np.isnan(dn), np.nan, out)
    return np.concatenate([[np.nan], out])


def macd(c: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9):
    line = ema(c, fast) - ema(c, slow)
    sig = ema(line, signal)          # seeded from the first valid MACD value
    return line, sig, line - sig


def rolling_max(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x, dtype=float).rolling(n, min_periods=n).max().to_numpy()


def rolling_min(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x, dtype=float).rolling(n, min_periods=n).min().to_numpy()


def shift(x: np.ndarray, k: int = 1, fill: float = np.nan) -> np.ndarray:
    x = np.asarray(x)
    if k <= 0:
        return x.copy()
    out = np.empty_like(x, dtype=float if x.dtype.kind == "f" else x.dtype)
    out[:k] = fill
    out[k:] = x[:-k]
    return out


def shift_bool(x: np.ndarray, k: int = 1) -> np.ndarray:
    out = np.zeros(len(x), dtype=bool)
    if k < len(x):
        out[k:] = x[:-k]
    return out


def cross_over(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    pa, pb = shift(a), shift(b)
    with np.errstate(invalid="ignore"):
        return (a > b) & (pa <= pb)


def cross_under(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    pa, pb = shift(a), shift(b)
    with np.errstate(invalid="ignore"):
        return (a < b) & (pa >= pb)


def gt(a, b) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return np.asarray(a > b, dtype=bool)


def lt(a, b) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return np.asarray(a < b, dtype=bool)


def supertrend(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 10, mult: float = 3.0):
    """TradingView ta.supertrend. Returns (line, direction) with direction +1 up, -1 down."""
    a = atr(h, l, c, n)
    hl2 = (h + l) / 2.0
    up_b = hl2 - mult * a
    dn_b = hl2 + mult * a
    size = len(c)
    fu, fd = np.full(size, np.nan), np.full(size, np.nan)
    line, dirn = np.full(size, np.nan), np.zeros(size)
    for i in range(size):
        if np.isnan(a[i]):
            continue
        if i == 0 or np.isnan(fu[i - 1]):
            fu[i], fd[i] = up_b[i], dn_b[i]
            dirn[i] = 1.0
            line[i] = fu[i]
            continue
        fu[i] = up_b[i] if (up_b[i] > fu[i - 1] or c[i - 1] < fu[i - 1]) else fu[i - 1]
        fd[i] = dn_b[i] if (dn_b[i] < fd[i - 1] or c[i - 1] > fd[i - 1]) else fd[i - 1]
        if dirn[i - 1] == -1.0:
            dirn[i] = 1.0 if c[i] > fd[i] else -1.0
        else:
            dirn[i] = -1.0 if c[i] < fu[i] else 1.0
        line[i] = fu[i] if dirn[i] == 1.0 else fd[i]
    return line, dirn


def adx(h: np.ndarray, l: np.ndarray, c: np.ndarray, n: int = 14):
    """(adx, +DI, -DI), Wilder smoothing."""
    up = np.diff(h, prepend=np.nan)
    dn = -np.diff(l, prepend=np.nan)
    plus_dm = np.where((up > dn) & (up > 0), up, 0.0)[1:]
    minus_dm = np.where((dn > up) & (dn > 0), dn, 0.0)[1:]
    tr = true_range(h, l, c)[1:]
    str_ = rma(tr, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100.0 * rma(plus_dm, n) / str_
        mdi = 100.0 * rma(minus_dm, n) / str_
        dx = 100.0 * np.abs(pdi - mdi) / (pdi + mdi)
    dx = np.where(np.isfinite(dx), dx, 0.0)
    first = n - 1
    adx_v = np.full(len(dx), np.nan)
    if len(dx) > first:
        adx_v[first:] = rma(dx[first:], n)
    pad = np.array([np.nan])
    return np.concatenate([pad, adx_v]), np.concatenate([pad, pdi]), np.concatenate([pad, mdi])


def pivots(h: np.ndarray, l: np.ndarray, length: int):
    """Confirmed swing points.

    A swing high at bar p is the strict highest of the ``length`` bars before it and
    at least as high as the ``length`` bars after it. It is only KNOWN at bar
    p + length (confirmation), so the arrays are indexed by confirmation bar:
    ``ph[j]`` is the level of the swing high confirmed at j (NaN if none) and
    ``ph_bar[j]`` its bar index p.
    """
    size = len(h)
    L = int(length)
    ph, pl = np.full(size, np.nan), np.full(size, np.nan)
    ph_bar, pl_bar = np.full(size, -1, dtype=np.int64), np.full(size, -1, dtype=np.int64)
    if size < 2 * L + 1:
        return ph, pl, ph_bar, pl_bar
    from numpy.lib.stride_tricks import sliding_window_view as swv
    left_h = swv(h, L)[:-1].max(axis=1)        # max(h[p-L..p-1]) for p = L..size-1
    left_l = swv(l, L)[:-1].min(axis=1)
    right_h = swv(h, L)[1:].max(axis=1)         # max(h[p+1..p+L]) for p = 0..size-L-1
    right_l = swv(l, L)[1:].min(axis=1)
    p = np.arange(L, size - L)
    is_ph = (h[p] > left_h[p - L]) & (h[p] >= right_h[p])
    is_pl = (l[p] < left_l[p - L]) & (l[p] <= right_l[p])
    jh, jl = p[is_ph] + L, p[is_pl] + L
    ph[jh], ph_bar[jh] = h[p[is_ph]], p[is_ph]
    pl[jl], pl_bar[jl] = l[p[is_pl]], p[is_pl]
    return ph, pl, ph_bar, pl_bar


def last_confirmed(levels: np.ndarray) -> np.ndarray:
    """Forward-fill confirmed swing levels (the latest known swing at each bar)."""
    return pd.Series(levels, dtype=float).ffill().to_numpy()
