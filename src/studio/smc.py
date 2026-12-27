"""Smart-money-concept detectors: structure (BOS/CHoCH), Order Block, FVG, liquidity sweep.

Simple bar loops over numpy arrays. Every event is stamped on the bar where it
is CONFIRMED (a swing only exists ``swing_len`` bars after its extreme; an FVG
only at the close of its third candle; an OB only when the break happens), so
the output for bars <= k never changes when bars after k are added.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .indicators import pivots


@dataclass
class Zone:
    side: int            # +1 bullish, -1 bearish
    i1: int              # first bar of the zone (OB candle / FVG first candle)
    created: int         # bar where the zone became known
    top: float
    bottom: float
    touched: bool = False
    end: int | None = None


@dataclass
class SmcOut:
    signals: dict[str, np.ndarray]
    zones: list[Zone] = field(default_factory=list)
    segments: list[tuple[int, int, float, str, int]] = field(default_factory=list)  # (i1, i2, level, label, side)
    trend: np.ndarray | None = None


def structure(h: np.ndarray, l: np.ndarray, c: np.ndarray, swing_len: int,
              break_on: str = "close") -> SmcOut:
    """BOS / CHoCH from confirmed swings.

    A break happens when the close (or wick) goes beyond the latest confirmed,
    not-yet-broken swing high/low. Breaking against the current trend is a
    CHoCH, with the trend a BOS. Each swing can be broken once.
    """
    n = len(c)
    ph, pl, phb, plb = pivots(h, l, swing_len)
    names = ("bos_bull", "bos_bear", "choch_bull", "choch_bear")
    sig = {k: np.zeros(n, dtype=bool) for k in names}
    trend_arr = np.zeros(n)
    segs: list[tuple[int, int, float, str, int]] = []
    last_h = last_l = np.nan
    hb = lb = -1
    h_on = l_on = False
    trend = 0
    for j in range(n):
        if not np.isnan(ph[j]):
            last_h, hb, h_on = ph[j], int(phb[j]), True
        if not np.isnan(pl[j]):
            last_l, lb, l_on = pl[j], int(plb[j]), True
        up = c[j] if break_on == "close" else h[j]
        dn = c[j] if break_on == "close" else l[j]
        if h_on and up > last_h:
            h_on = False
            kind = "choch_bull" if trend == -1 else "bos_bull"
            sig[kind][j] = True
            segs.append((hb, j, float(last_h), "CHoCH" if trend == -1 else "BOS", 1))
            trend = 1
        if l_on and dn < last_l:
            l_on = False
            kind = "choch_bear" if trend == 1 else "bos_bear"
            sig[kind][j] = True
            segs.append((lb, j, float(last_l), "CHoCH" if trend == 1 else "BOS", -1))
            trend = -1
        trend_arr[j] = trend
    sig["break_bull"] = sig["bos_bull"] | sig["choch_bull"]
    sig["break_bear"] = sig["bos_bear"] | sig["choch_bear"]
    sig["trend_up"] = trend_arr == 1
    sig["trend_down"] = trend_arr == -1
    return SmcOut(signals=sig, segments=segs, trend=trend_arr)


def _invalid(z: Zone, i: int, h, l, c, mode: str) -> bool:
    if z.side > 0:
        return (c[i] < z.bottom) if mode == "close" else (l[i] < z.bottom)
    return (c[i] > z.top) if mode == "close" else (h[i] > z.top)


def _walk_zones(zones_by_bar: dict[int, list[Zone]], n: int, h, l, c, mode: str,
                touch_level, max_active: int) -> tuple[np.ndarray, np.ndarray, list[Zone]]:
    """Track zones bar by bar: first touch -> retest signal, invalidation -> zone ends."""
    bull, bear = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    active: list[Zone] = []
    allz: list[Zone] = []
    for i in range(n):
        still = []
        for z in active:
            if _invalid(z, i, h, l, c, mode):
                z.end = i
                continue
            if not z.touched:
                lvl = touch_level(z)
                hit = l[i] <= lvl if z.side > 0 else h[i] >= lvl
                if hit:
                    z.touched = True
                    (bull if z.side > 0 else bear)[i] = True
            still.append(z)
        active = still
        for z in zones_by_bar.get(i, []):   # known at the close of bar i, tradable from i+1
            allz.append(z)
            active.append(z)
            same = [a for a in active if a.side == z.side]
            if len(same) > max_active:
                old = same[0]
                old.end = i
                active.remove(old)
    return bull, bear, allz


def order_blocks(o, h, l, c, atr_v, swing_len: int, displacement_atr: float, mitigation: str,
                 max_active: int = 10) -> SmcOut:
    """Order Block: the last opposite candle before a displacement candle that breaks structure.

    Bullish OB: on a close above the latest confirmed swing high, where the breaking
    candle's body is >= ``displacement_atr`` x ATR, the last bearish candle between the
    swing high and the break is the zone (its high..low). Signal ``bull_retest`` on the
    first later bar whose low reaches the zone top while the zone is still valid.
    The zone ends when price closes (or wicks, by ``mitigation``) beyond its far edge.
    """
    n = len(c)
    st = structure(h, l, c, swing_len, "close")
    zones_by_bar: dict[int, list[Zone]] = {}
    for (pb, j, _lvl, _lab, side) in st.segments:
        bull = side > 0
        body = abs(c[j] - o[j])
        a = atr_v[j]
        if displacement_atr > 0 and (np.isnan(a) or body < displacement_atr * a):
            continue
        lo, hi = pb + 1, j - 1
        want = (lambda k: c[k] < o[k]) if bull else (lambda k: c[k] > o[k])
        k_sel = -1
        for k in range(hi, lo - 1, -1):
            if want(k):
                k_sel = k
                break
        if k_sel < 0:
            rng = np.arange(pb, j)
            if len(rng) == 0:
                continue
            k_sel = int(rng[np.argmin(l[rng])]) if bull else int(rng[np.argmax(h[rng])])
        z = Zone(side=1 if bull else -1, i1=k_sel, created=j, top=float(h[k_sel]), bottom=float(l[k_sel]))
        zones_by_bar.setdefault(j, []).append(z)
    bull_r, bear_r, allz = _walk_zones(zones_by_bar, n, h, l, c, mitigation,
                                       lambda z: z.top if z.side > 0 else z.bottom, max_active)
    sig = {"bull_retest": bull_r, "bear_retest": bear_r}
    for name in ("bull_created", "bear_created"):
        sig[name] = np.zeros(n, dtype=bool)
    for z in allz:
        sig["bull_created" if z.side > 0 else "bear_created"][z.created] = True
    return SmcOut(signals=sig, zones=allz)


def fair_value_gaps(h, l, c, atr_v, min_gap_atr: float, entry_at: str, mitigation: str,
                    max_active: int = 10) -> SmcOut:
    """FVG: a 3-candle imbalance, known at the close of the third candle.

    Bullish: low[i] > high[i-2] -> zone high[i-2]..low[i]. Signal ``bull_retest`` on the
    first later bar that reaches the gap's near edge (``entry_at=edge``) or its middle
    (``mid``, consequent encroachment). The gap is filled (zone ends) when price closes or
    wicks beyond the far edge.
    """
    n = len(c)
    zones_by_bar: dict[int, list[Zone]] = {}
    for i in range(2, n):
        a = atr_v[i]
        need = 0.0
        if min_gap_atr > 0:
            if np.isnan(a):
                continue
            need = min_gap_atr * a
        if l[i] > h[i - 2] and (l[i] - h[i - 2]) >= need and l[i] - h[i - 2] > 0:
            zones_by_bar.setdefault(i, []).append(Zone(1, i - 1, i, float(l[i]), float(h[i - 2])))
        elif h[i] < l[i - 2] and (l[i - 2] - h[i]) >= need and l[i - 2] - h[i] > 0:
            zones_by_bar.setdefault(i, []).append(Zone(-1, i - 1, i, float(l[i - 2]), float(h[i])))

    def lvl(z: Zone) -> float:
        if entry_at == "mid":
            return (z.top + z.bottom) / 2.0
        return z.top if z.side > 0 else z.bottom

    bull_r, bear_r, allz = _walk_zones(zones_by_bar, n, h, l, c, mitigation, lvl, max_active)
    sig = {"bull_retest": bull_r, "bear_retest": bear_r,
           "bull_created": np.zeros(n, dtype=bool), "bear_created": np.zeros(n, dtype=bool)}
    for z in allz:
        sig["bull_created" if z.side > 0 else "bear_created"][z.created] = True
    return SmcOut(signals=sig, zones=allz)


def liquidity_sweeps(h, l, c, swing_len: int) -> SmcOut:
    """Wick beyond the latest confirmed swing, then a close back inside on the same bar.

    ``sweep_low`` (long): low < swing low and close > swing low. A close beyond the level
    is a real break, not a sweep; either way the level is used up.
    """
    n = len(c)
    ph, pl, phb, plb = pivots(h, l, swing_len)
    sl, sh = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    segs: list[tuple[int, int, float, str, int]] = []
    lo = hi = np.nan
    lob = hib = -1
    lo_on = hi_on = False
    for j in range(n):
        if not np.isnan(pl[j]):
            lo, lob, lo_on = pl[j], int(plb[j]), True
        if not np.isnan(ph[j]):
            hi, hib, hi_on = ph[j], int(phb[j]), True
        if lo_on and l[j] < lo:
            lo_on = False
            if c[j] > lo:
                sl[j] = True
                segs.append((lob, j, float(lo), "Sweep low", 1))
        if hi_on and h[j] > hi:
            hi_on = False
            if c[j] < hi:
                sh[j] = True
                segs.append((hib, j, float(hi), "Sweep high", -1))
    return SmcOut(signals={"sweep_low": sl, "sweep_high": sh}, segments=segs)
