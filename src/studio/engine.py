"""Run one normalised StrategySpec on one candle frame: signals, backtest, overlays.

``evaluate`` is the shared core (used by /studio/run and by the scan job);
``run_payload`` builds the full /studio/run response.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

import numpy as np

from . import backtest as bt
from . import indicators as ind
from .blocks import BLOCKS, Ctx, Result, htf_bars_needed, pkey
from .spec import overlay_spec, used_blocks

INVALID_WARN_FRAC = 0.10       # warn when a condition is undefined on > 10% of the shown bars

MIN_TRADES = 30
EXIT_TEXT = {"tp": "TP", "sl": "SL", "opposite": "Balik arah", "max_bars": "Batas bar", "end": "Akhir data"}


def warmup_bars(spec: dict, timeframe: str) -> int:
    """Bars the used blocks need before their first meaningful value."""
    w = 3 * 14 + 3   # ATR 14 (3x length to settle the RMA seed) + swing stop pivots
    for bid, params in used_blocks(spec):
        w = max(w, int(BLOCKS[bid].warmup(params, timeframe)))
    return w


def htf_needs(spec: dict, timeframe: str, chart_bars: int) -> dict[str, int]:
    """{higher timeframe: bars to fetch} for every htf_ema in the spec."""
    out: dict[str, int] = {}
    for bid, params in used_blocks(spec):
        if bid == "htf_ema":
            out[params["htf"]] = max(out.get(params["htf"], 0), htf_bars_needed(params, timeframe, chart_bars))
    return out


def load_ctx(src, symbol: str, timeframe: str, display_bars: int, spec: dict,
             deadline: Optional[float] = None, max_fetch: Optional[int] = None) -> Ctx:
    """Fetch the chart bars (+ warm-up) and any higher-TF bars the spec needs."""
    fetch = display_bars + warmup_bars(spec, timeframe)
    if max_fetch:
        fetch = min(fetch, max_fetch)
    df = src.klines(symbol, timeframe, fetch, deadline)
    htf = {}
    for h, n in htf_needs(spec, timeframe, max(len(df), 1)).items():
        htf[h] = src.klines(symbol, h, n, deadline)
    return Ctx.from_df(df, timeframe, htf)


def reason_label(cond: dict) -> str:
    b = BLOCKS[cond["block"]]
    p = cond["params"]
    label = b.signal(cond["signal"]).label
    if b.id == "ema_trend":
        return f"{label} {p['length']}"
    if b.id == "htf_ema":
        return f"{label} ({p['htf']}, EMA {p['length']})"
    return label


@dataclass
class Evaluation:
    ctx: Ctx
    results: dict[tuple, Result]
    long_raw: np.ndarray
    short_raw: np.ndarray
    long_entry: np.ndarray
    short_entry: np.ndarray
    trades: list
    equity: np.ndarray
    equity_worst: np.ndarray
    start: int
    display_start: int
    stats: dict
    spec: dict


def _check(deadline: Optional[float]) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise TimeoutError("waktu hitung habis")


def side_signal(spec: dict, results: dict, side: str, n: int) -> np.ndarray:
    conds = spec[f"entry_{side}"] + spec[f"filters_{side}"]
    if not spec[f"entry_{side}"]:
        return np.zeros(n, dtype=bool)
    out = np.ones(n, dtype=bool)
    for cnd in conds:
        out &= results[(cnd["block"], tuple(sorted(cnd["params"].items())))].signals[cnd["signal"]]
    return out


def compute_blocks(ctx: Ctx, spec: dict, deadline: Optional[float] = None) -> dict[tuple, Result]:
    out = {}
    for bid, params in used_blocks(spec):
        _check(deadline)
        out[(bid, tuple(sorted(params.items())))] = BLOCKS[bid].compute(ctx, params)
    return out


def evaluate(ctx: Ctx, spec: dict, display_bars: Optional[int] = None,
             deadline: Optional[float] = None) -> Evaluation:
    """Signals + backtest. Trades start after the warm-up and inside the last ``display_bars`` bars."""
    n = ctx.n
    results = compute_blocks(ctx, spec, deadline)
    _check(deadline)
    long_raw = side_signal(spec, results, "long", n)
    short_raw = side_signal(spec, results, "short", n)
    ds = max(0, n - display_bars) if display_bars else 0
    start = min(n, max(ds, warmup_bars(spec, ctx.timeframe)))
    tradable = np.arange(n) >= start
    d = spec["direction"]
    long_entry = long_raw & tradable & (d in ("long", "both"))
    short_entry = short_raw & tradable & (d in ("short", "both"))
    ph, pl, _, _ = ind.pivots(ctx.h, ctx.l, bt.SWING_SL_LEN)
    trades, eq, worst = bt.run(ctx.o, ctx.h, ctx.l, ctx.c, long_entry, short_entry, long_raw & tradable,
                        short_raw & tradable, spec["exit"], spec["costs"], ctx.atr(14),
                        ind.last_confirmed(pl), ind.last_confirmed(ph), start)
    st = bt.stats(trades, eq, ds, worst)
    st.update({"from_t": int(ctx.t[ds]) if n else None, "to_t": int(ctx.t[-1]) if n else None,
               "bars": int(n - ds)})
    return Evaluation(ctx, results, long_raw, short_raw, long_entry, short_entry, trades, eq, worst, start, ds,
                      st, spec)


def signal_now(ev: Evaluation) -> Optional[dict]:
    """The entry signal on the last closed bar, or None."""
    n = ev.ctx.n
    if n == 0:
        return None
    for side, arr in (("long", ev.long_entry), ("short", ev.short_entry)):
        if arr[n - 1]:
            conds = ev.spec[f"entry_{side}"] + ev.spec[f"filters_{side}"]
            return {"side": side, "t": int(ev.ctx.t[n - 1]), "reasons": [reason_label(c) for c in conds]}
    return None


def bars_since_signal(ev: Evaluation) -> Optional[int]:
    idx = np.flatnonzero(ev.long_entry | ev.short_entry)
    return int(ev.ctx.n - 1 - idx[-1]) if len(idx) else None


def warnings(ev: Evaluation) -> list[str]:
    st, out = ev.stats, []
    n_tr = st["trades"]
    if n_tr == 0:
        out.append("Tidak ada trade di periode ini. Coba longgarkan syarat atau tambah jumlah bar.")
    elif n_tr < MIN_TRADES:
        out.append(f"Baru {n_tr} trade: hasil belum bisa dipercaya (minimal {MIN_TRADES}).")
    if st["bars"] < 500:
        out.append(f"Sampel pendek ({st['bars']} bar): hasil gampang berubah kalau periodenya digeser.")
    if ev.start > ev.display_start:
        out.append(f"{ev.start - ev.display_start} bar pertama dipakai untuk pemanasan indikator, "
                   "jadi tidak ada trade di sana.")
    tradable = np.arange(ev.ctx.n) >= ev.start
    seen = set()
    for side in ("long", "short"):
        if ev.spec["direction"] not in (side, "both"):
            continue
        for c in ev.spec[f"entry_{side}"] + ev.spec[f"filters_{side}"]:
            key = (c["block"], tuple(sorted(c["params"].items())), c["signal"])
            if key in seen:
                continue
            seen.add(key)
            arr = ev.results[key[:2]].signals[c["signal"]]
            if not (arr & tradable).any():
                out.append(f"Sinyal '{reason_label(c)}' tidak pernah muncul di periode ini.")
    shown = max(1, ev.ctx.n - ev.display_start)
    warned_blocks = set()
    active = {(c["block"], tuple(sorted(c["params"].items())))
              for side in ("long", "short") if ev.spec["direction"] in (side, "both")
              for c in ev.spec[f"entry_{side}"] + ev.spec[f"filters_{side}"]}
    for (bid, params), res in ev.results.items():
        if res.valid is None or bid in warned_blocks or (bid, params) not in active:
            continue
        bad = int((~res.valid[ev.display_start:]).sum())
        if bad / shown > INVALID_WARN_FRAC:
            warned_blocks.add(bid)
            out.append(f"Indikator {BLOCKS[bid].name} belum terbentuk di {bad / shown * 100:.0f}% bar yang "
                       "ditampilkan (data kurang panjang), jadi syaratnya tidak terpenuhi di sana.")
    wins = [t.pnl_frac for t in ev.trades if t.pnl_frac > 0]
    if n_tr >= 3 and wins and sum(wins) > 0 and max(wins) > 0.5 * sum(wins) and st["total_return_pct"] > 0:
        out.append("Lebih dari separuh profit datang dari satu trade: hasilnya rapuh.")
    if st["max_drawdown_pct"] >= 30:
        out.append(f"Drawdown besar ({st['max_drawdown_pct']:.1f}%).")
    if n_tr and n_tr < MIN_TRADES and st["win_rate"] >= 80:
        out.append("Win rate sangat tinggi dengan sedikit trade: kemungkinan besar kebetulan.")
    return out


# ── response building ────────────────────────────────────────────────────

def _f(x) -> Optional[float]:
    """JSON-safe float rounded to 8 significant digits (NaN/inf -> None); keeps payloads small."""
    if x is None:
        return None
    x = float(x)
    return None if not np.isfinite(x) else float(f"{x:.8g}")


def _overlays(ev: Evaluation) -> tuple[list[dict], list[dict]]:
    return overlay_shapes(ev.ctx, ev.results, ev.display_start)


def overlay_shapes(ctx: Ctx, results: dict[tuple, Result], ds: int) -> tuple[list[dict], list[dict]]:
    """Lines and boxes of computed blocks, from bar ``ds`` on (the shown window)."""
    t = ctx.t
    lines: list[dict] = []
    boxes: list[dict] = []
    seen_lines: set = set()
    for (bid, _), res in results.items():
        for ln in res.lines:
            if ln["id"] in seen_lines:
                continue
            seen_lines.add(ln["id"])
            out = {k: ln[k] for k in ("id", "label", "pane") if k in ln}
            if "group" in ln:
                out["group"] = ln["group"]
            if "segment" in ln:
                i1, i2, lvl = ln["segment"]
                if i2 < ds:
                    continue
                out["points"] = [{"t": int(t[max(i1, ds)]), "v": _f(lvl)}, {"t": int(t[i2]), "v": _f(lvl)}]
            else:
                vals = ln["values"][ds:]
                pts = [{"t": int(ti), "v": _f(v)} for ti, v in zip(t[ds:], vals)]
                k = 0
                while k < len(pts) and pts[k]["v"] is None:
                    k += 1
                out["points"] = pts[k:]
                if not out["points"]:
                    continue
            lines.append(out)
        for bx in res.boxes:
            if bx["i2"] is not None and bx["i2"] < ds:
                continue
            boxes.append({"id": bx["id"], "label": bx["label"], "kind": bx["kind"],
                          "t1": int(t[max(bx["i1"], ds)]), "t2": None if bx["i2"] is None else int(t[bx["i2"]]),
                          "top": _f(bx["top"]), "bottom": _f(bx["bottom"])})
    return lines, boxes


def _trades_out(ev: Evaluation) -> tuple[list[dict], list[dict]]:
    t = ev.ctx.t
    trades, markers = [], []
    for tr in ev.trades:
        side = "long" if tr.side > 0 else "short"
        trades.append({"side": side, "entry_t": int(t[tr.entry_i]), "entry_price": _f(tr.entry_price),
                       "exit_t": int(t[tr.exit_i]), "exit_price": _f(tr.exit_price),
                       "pnl_pct": round(tr.pnl_frac * 100, 2),
                       "r_multiple": None if tr.r_multiple is None else round(tr.r_multiple, 2),
                       "exit_reason": tr.exit_reason, "sl": _f(tr.sl), "tp": _f(tr.tp)})
        markers.append({"t": int(t[tr.entry_i]), "kind": f"entry_{side}", "price": _f(tr.entry_price),
                        "text": "Long" if tr.side > 0 else "Short"})
        kind = {"tp": "exit_tp", "sl": "exit_sl"}.get(tr.exit_reason, "exit_other")
        markers.append({"t": int(t[tr.exit_i]), "kind": kind, "price": _f(tr.exit_price),
                        "text": EXIT_TEXT.get(tr.exit_reason, tr.exit_reason)})
    markers.sort(key=lambda m: m["t"])
    return trades, markers


def _candles(ctx: Ctx, ds: int) -> list[dict]:
    t = ctx.t
    return [{"t": int(t[i]), "o": _f(ctx.o[i]), "h": _f(ctx.h[i]), "l": _f(ctx.l[i]),
             "c": _f(ctx.c[i]), "v": _f(ctx.v[i])} for i in range(ds, ctx.n)]


def overlays_payload(ctx: Ctx, blocks: list[dict], symbol: str, display_bars: int,
                     deadline: Optional[float] = None) -> dict:
    """/studio/overlays response: candles + the drawings of the chosen indicator blocks.
    Same block code (causal, closed bars only) as /run, but no signals, trades or backtest."""
    results = compute_blocks(ctx, overlay_spec(blocks), deadline)
    _check(deadline)
    ds = max(0, ctx.n - display_bars)
    lines, boxes = overlay_shapes(ctx, results, ds)
    return {"symbol": symbol, "timeframe": ctx.timeframe, "candles": _candles(ctx, ds),
            "overlays": {"lines": lines, "boxes": boxes, "markers": []}}


def run_payload(ctx: Ctx, spec: dict, symbol: str, display_bars: int,
                deadline: Optional[float] = None) -> dict:
    """Full /studio/run response for one symbol."""
    ev = evaluate(ctx, spec, display_bars, deadline)
    _check(deadline)
    ds, t = ev.display_start, ctx.t
    candles = _candles(ctx, ds)
    lines, boxes = _overlays(ev)
    trades, markers = _trades_out(ev)
    equity = [{"t": int(t[i]), "v": round(float(ev.equity[i]), 4)} for i in range(ds, ctx.n)]
    return {"symbol": symbol, "timeframe": ctx.timeframe, "candles": candles,
            "overlays": {"lines": lines, "boxes": boxes, "markers": markers},
            "trades": trades, "equity": equity, "stats": ev.stats,
            "signal_now": signal_now(ev), "warnings": warnings(ev)}


def scan_row(ctx: Ctx, spec: dict, display_bars: int) -> dict:
    """Compact per-symbol scan result (no candles, no overlays)."""
    ev = evaluate(ctx, spec, display_bars)
    st = ev.stats
    return {"last_price": float(ctx.c[-1]), "signal_now": signal_now(ev),
            "bars_since_last_signal": bars_since_signal(ev),
            "stats": {k: st[k] for k in ("trades", "win_rate", "profit_factor", "total_return_pct",
                                         "max_drawdown_pct")}}


__all__ = ["evaluate", "run_payload", "overlays_payload", "overlay_shapes", "scan_row", "signal_now", "warnings", "warmup_bars", "pkey"]
