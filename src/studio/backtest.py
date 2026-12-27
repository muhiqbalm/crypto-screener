"""Bar-loop backtester with the Studio execution rules (no lookahead).

* Signals are read on a CLOSED bar i; the fill is at bar i+1's open plus slippage.
* Fee (fee_bps) on entry and on exit; slippage on entry and on stop / market exits
  (a take profit is a resting limit order: filled at its price, or at the open if
  the bar gaps through it).
* One position at a time, no pyramiding. An opposite signal closes at the next open
  and, when that side is allowed, opens the other way at the same open.
* SL and TP touched in the same bar -> the SL is assumed (conservative).
* A position still open on the last bar is closed at its close (exit_reason "end").
* The equity curve is marked at each close; a second "worst" series marks open positions
  at the bar's adverse extreme (low for longs, high for shorts, or the stop fill), so the
  max drawdown includes intrabar moves.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

SWING_SL_LEN = 5            # pivot length used by sl.type == "swing"
FALLBACK_SL_ATR = 1.5       # swing stop missing or on the wrong side -> 1.5 x ATR


@dataclass
class Trade:
    side: int
    entry_i: int
    entry_price: float
    sl: float
    tp: Optional[float]
    exit_i: int = -1
    exit_price: float = 0.0
    exit_reason: str = ""
    pnl_frac: float = 0.0
    r_multiple: Optional[float] = None


def _stops(side: int, entry: float, i_sig: int, exit_cfg: dict, atr: np.ndarray,
           swing_low: np.ndarray, swing_high: np.ndarray) -> Optional[tuple[float, Optional[float]]]:
    """(sl, tp) for an entry filled after signal bar i_sig; None when no stop can be set."""
    a = atr[i_sig]
    sl_cfg, tp_cfg = exit_cfg["sl"], exit_cfg["tp"]
    sl = None
    if sl_cfg["type"] == "percent":
        sl = entry * (1 - side * sl_cfg["value"] / 100.0)
    elif sl_cfg["type"] == "atr":
        if not np.isnan(a):
            sl = entry - side * sl_cfg["value"] * a
    else:  # swing: beyond the latest confirmed swing, plus value x ATR buffer
        lvl = swing_low[i_sig] if side > 0 else swing_high[i_sig]
        buf = 0.0 if np.isnan(a) else sl_cfg["value"] * a
        if not np.isnan(lvl):
            sl = lvl - side * buf
        if sl is None or side * (entry - sl) <= 0:
            sl = None if np.isnan(a) else entry - side * FALLBACK_SL_ATR * a
    if sl is None or side * (entry - sl) <= 0:
        return None
    risk = abs(entry - sl)
    t = tp_cfg["type"]
    if t == "none":
        tp = None
    elif t == "rr":
        tp = entry + side * tp_cfg["value"] * risk
    elif t == "atr":
        if np.isnan(a):
            return None
        tp = entry + side * tp_cfg["value"] * a
    else:
        tp = entry * (1 + side * tp_cfg["value"] / 100.0)
    if tp is not None and tp <= 0:
        tp = None
    return float(sl), (None if tp is None else float(tp))


def run(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray,
        long_entry: np.ndarray, short_entry: np.ndarray,
        long_signal: np.ndarray, short_signal: np.ndarray,
        exit_cfg: dict, costs: dict, atr: np.ndarray,
        swing_low: np.ndarray, swing_high: np.ndarray, start: int
        ) -> tuple[list[Trade], np.ndarray, np.ndarray]:
    """Simulate from bar ``start``. ``*_entry`` are the (direction-filtered) entry signals;
    ``*_signal`` the raw side signals used for the opposite-signal exit.
    Returns (trades, equity at each close, worst intrabar equity); both 100 before the first trade."""
    n = len(c)
    fee = costs["fee_bps"] / 1e4
    slip = costs["slippage_bps"] / 1e4
    use_opp, max_bars = exit_cfg["opposite_signal"], exit_cfg["max_bars"]
    trades: list[Trade] = []
    eq = np.full(n, 100.0)
    worst = np.full(n, 100.0)
    eq_closed = 100.0
    pos: Optional[Trade] = None
    pend_exit: Optional[str] = None
    pend_enter = 0

    def close(tr: Trade, i: int, price: float, reason: str) -> None:
        nonlocal eq_closed
        tr.exit_i, tr.exit_price, tr.exit_reason = i, price, reason
        e, x = tr.entry_price, price
        tr.pnl_frac = tr.side * (x - e) / e - fee * (1 + x / e)
        risk = abs(e - tr.sl)
        tr.r_multiple = (tr.side * (x - e) - fee * (e + x)) / risk if risk > 0 else None
        eq_closed *= 1 + tr.pnl_frac
        trades.append(tr)

    for i in range(max(1, start), n):
        # 1) orders decided at the previous close fill at this open
        if pend_exit and pos is not None:
            close(pos, i, o[i] * (1 - pos.side * slip), pend_exit)
            pos = None
        if pend_enter and pos is None:
            side = pend_enter
            entry = o[i] * (1 + side * slip)
            st = _stops(side, entry, i - 1, exit_cfg, atr, swing_low, swing_high)
            if st is not None:
                pos = Trade(side, i, float(entry), st[0], st[1])
        pend_exit, pend_enter = None, 0

        # 2) resting SL / TP inside this bar (SL first when both are touched)
        worst_i = eq_closed
        if pos is not None:
            s, sl, tp = pos.side, pos.sl, pos.tp
            e = pos.entry_price
            adverse = l[i] if s > 0 else h[i]
            if s * (o[i] - sl) <= 0:                        # gapped through the stop
                adverse = o[i] * (1 - s * slip)
            elif (l[i] <= sl) if s > 0 else (h[i] >= sl):
                adverse = sl * (1 - s * slip)
            worst_i = eq_closed * (1 + s * (adverse - e) / e - fee * (1 + adverse / e))
            if s * (o[i] - sl) <= 0:
                close(pos, i, o[i] * (1 - s * slip), "sl")
                pos = None
            elif (l[i] <= sl) if s > 0 else (h[i] >= sl):
                close(pos, i, sl * (1 - s * slip), "sl")
                pos = None
            elif tp is not None and s * (o[i] - tp) >= 0:   # gapped through the target
                close(pos, i, float(o[i]), "tp")
                pos = None
            elif tp is not None and ((h[i] >= tp) if s > 0 else (l[i] <= tp)):
                close(pos, i, tp, "tp")
                pos = None

        # 3) decisions on this closed bar, executed at the next open
        if pos is not None:
            opp = short_signal[i] if pos.side > 0 else long_signal[i]
            if use_opp and opp:
                pend_exit = "opposite"
                rev = short_entry[i] if pos.side > 0 else long_entry[i]
                pend_enter = -pos.side if rev else 0
            elif max_bars and (i - pos.entry_i + 1) >= max_bars:
                pend_exit = "max_bars"
        elif long_entry[i]:
            pend_enter = 1
        elif short_entry[i]:
            pend_enter = -1

        if pos is not None:
            e = pos.entry_price
            eq[i] = eq_closed * (1 + pos.side * (c[i] - e) / e - fee)
        else:
            eq[i] = eq_closed
        worst[i] = min(worst_i, eq[i])

    if pos is not None:
        px = c[n - 1] * (1 - pos.side * slip)
        close(pos, n - 1, float(px), "end")
        eq[n - 1] = eq_closed
        worst[n - 1] = min(worst[n - 1], eq_closed)
    return trades, eq, worst


def stats(trades: list[Trade], eq: np.ndarray, start: int, worst: Optional[np.ndarray] = None) -> dict:
    """Summary numbers (percent values rounded to 2 decimals). Max drawdown runs from the
    highest close-marked equity to the worst intrabar equity after it."""
    pnl = np.array([tr.pnl_frac * 100 for tr in trades], dtype=float)
    rs = [tr.r_multiple for tr in trades if tr.r_multiple is not None]
    seg = eq[start:] if len(eq) > start else eq[-1:]
    low = seg if worst is None else (worst[start:] if len(worst) > start else worst[-1:])
    dd = 0.0
    if len(seg):
        peak = np.maximum.accumulate(seg)
        prev = np.maximum.accumulate(np.concatenate([seg[:1], seg[:-1]]))   # peak BEFORE this bar
        dd = float(max(np.max((peak - seg) / peak), np.max((prev - low) / prev)) * 100)
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    gross_loss = float(-losses.sum())
    if not len(pnl):
        pf = None
    elif gross_loss <= 0:
        pf = None
    else:
        pf = round(float(wins.sum()) / gross_loss, 2)
    return {
        "trades": int(len(pnl)),
        "win_rate": round(float(len(wins) / len(pnl) * 100), 1) if len(pnl) else 0.0,
        "profit_factor": pf,
        "total_return_pct": round(float(seg[-1] / 100.0 - 1) * 100, 2) if len(seg) else 0.0,
        "max_drawdown_pct": round(dd, 2),
        "avg_r": round(float(np.mean(rs)), 2) if rs else None,
        "expectancy_pct": round(float(pnl.mean()), 2) if len(pnl) else None,
    }
