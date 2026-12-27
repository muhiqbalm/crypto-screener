"""Strategy block library: params, signals, roles and overlays per block.

Each block's ``compute(ctx, params)`` returns boolean signal arrays (one value per
bar, True on the CLOSED bar where the condition holds) plus overlay data for the
chart. All math is causal, so signals never repaint.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np

from . import indicators as ind
from . import smc

TF_SECONDS = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
TIMEFRAMES = ["15m", "1h", "4h", "1d"]
CATEGORIES = ("smc", "tren", "momentum", "volatilitas", "volume")


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    type: str                       # int | float | bool | choice
    default: Any
    min: Optional[float] = None
    max: Optional[float] = None
    step: Optional[float] = None
    choices: Optional[tuple] = None

    def public(self) -> dict:
        d: dict[str, Any] = {"key": self.key, "label": self.label, "type": self.type, "default": self.default}
        if self.type in ("int", "float"):
            d.update({"min": self.min, "max": self.max, "step": self.step})
        if self.type == "choice":
            d["choices"] = list(self.choices or ())
        return d


@dataclass(frozen=True)
class Signal:
    id: str
    label: str
    side: str                       # long | short | any


@dataclass
class Ctx:
    """Price arrays for one symbol/timeframe plus a small indicator cache."""
    t: np.ndarray                   # bar open time, unix seconds
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    timeframe: str
    htf: dict = field(default_factory=dict)        # {"1d": DataFrame(t, c)} closed higher-TF bars
    _cache: dict = field(default_factory=dict)

    @property
    def n(self) -> int:
        return len(self.c)

    def atr(self, n: int = 14) -> np.ndarray:
        key = ("atr", n)
        if key not in self._cache:
            self._cache[key] = ind.atr(self.h, self.l, self.c, n)
        return self._cache[key]

    def ema(self, n: int) -> np.ndarray:
        key = ("ema", n)
        if key not in self._cache:
            self._cache[key] = ind.ema(self.c, n)
        return self._cache[key]

    @classmethod
    def from_df(cls, df, timeframe: str, htf: Optional[dict] = None) -> "Ctx":
        f = lambda col: df[col].to_numpy(dtype=float)  # noqa: E731
        return cls(t=df["t"].to_numpy(dtype=np.int64), o=f("o"), h=f("h"), l=f("l"), c=f("c"), v=f("v"),
                   timeframe=timeframe, htf=dict(htf or {}))


@dataclass
class Result:
    signals: dict[str, np.ndarray]
    lines: list[dict] = field(default_factory=list)     # {id,label,pane,group?, values | segment}
    boxes: list[dict] = field(default_factory=list)     # {id,label,kind,i1,i2,top,bottom}
    valid: Optional[np.ndarray] = None                  # bars where the indicator is defined (None: all)


@dataclass(frozen=True)
class Block:
    id: str
    name: str
    category: str
    description: str
    params: tuple[Param, ...]
    signals: tuple[Signal, ...]
    roles: tuple[str, ...]
    overlay: Optional[str]          # price | pane | None
    compute: Callable[[Ctx, dict], Result]
    warmup: Callable[[dict, str], int]

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "category": self.category, "description": self.description,
                "params": [p.public() for p in self.params],
                "signals": [{"id": s.id, "label": s.label, "side": s.side} for s in self.signals],
                "roles": list(self.roles), "overlay": self.overlay}

    def param(self, key: str) -> Optional[Param]:
        return next((p for p in self.params if p.key == key), None)

    def signal(self, sid: str) -> Optional[Signal]:
        return next((s for s in self.signals if s.id == sid), None)

    def defaults(self) -> dict:
        return {p.key: p.default for p in self.params}


def pkey(block_id: str, params: dict) -> str:
    """Stable overlay id prefix, e.g. ``ema_trend:200``."""
    return f"{block_id}:" + ",".join(str(params[k]) for k in sorted(params))


def _line(bid: str, p: dict, suffix: str, label: str, values: np.ndarray, pane: str = "price") -> dict:
    lid = pkey(bid, p) + (f":{suffix}" if suffix else "")
    d = {"id": lid, "label": label, "pane": pane, "values": values}
    if pane == "lower":
        d["group"] = pkey(bid, p)
    return d


def _segments(bid: str, p: dict, segs, last: int = 40) -> list[dict]:
    out = []
    for (i1, i2, lvl, lab, _side) in segs[-last:]:
        out.append({"id": f"{pkey(bid, p)}:{i1}:{i2}", "label": lab, "pane": "price",
                    "segment": (i1, i2, lvl)})
    return out


def _boxes(prefix: str, zones, labels: dict, kinds: dict, last: int = 60) -> list[dict]:
    out = []
    for z in zones[-last:]:
        out.append({"id": f"{prefix}:{z.i1}:{z.side}", "label": labels[z.side], "kind": kinds[z.side],
                    "i1": z.i1, "i2": z.end, "top": z.top, "bottom": z.bottom})
    return out


# ── SMC ──────────────────────────────────────────────────────────────────

def _c_order_block(ctx: Ctx, p: dict) -> Result:
    out = smc.order_blocks(ctx.o, ctx.h, ctx.l, ctx.c, ctx.atr(14), p["swing_len"], p["displacement_atr"],
                           p["mitigation"])
    boxes = _boxes(f"ob:{pkey('order_block', p)}", out.zones, {1: "OB bullish", -1: "OB bearish"},
                   {1: "ob_bull", -1: "ob_bear"})
    return Result(out.signals, boxes=boxes)


def _c_fvg(ctx: Ctx, p: dict) -> Result:
    out = smc.fair_value_gaps(ctx.h, ctx.l, ctx.c, ctx.atr(14), p["min_gap_atr"], p["entry_at"], p["mitigation"])
    boxes = _boxes(f"fvg:{pkey('fvg', p)}", out.zones, {1: "FVG bullish", -1: "FVG bearish"},
                   {1: "fvg_bull", -1: "fvg_bear"})
    return Result(out.signals, boxes=boxes)


def _c_structure(ctx: Ctx, p: dict) -> Result:
    out = smc.structure(ctx.h, ctx.l, ctx.c, p["swing_len"], p["break_on"])
    return Result(out.signals, lines=_segments("market_structure", p, out.segments))


def _c_sweep(ctx: Ctx, p: dict) -> Result:
    out = smc.liquidity_sweeps(ctx.h, ctx.l, ctx.c, p["swing_len"])
    return Result(out.signals, lines=_segments("liquidity_sweep", p, out.segments))


# ── trend ────────────────────────────────────────────────────────────────

def _c_ema_cross(ctx: Ctx, p: dict) -> Result:
    f, s = ctx.ema(p["fast"]), ctx.ema(p["slow"])
    sig = {"cross_up": ind.cross_over(f, s), "cross_down": ind.cross_under(f, s),
           "fast_above": ind.gt(f, s), "fast_below": ind.lt(f, s)}
    return Result(sig, valid=~np.isnan(s), lines=[_line("ema_cross", p, "fast", f"EMA {p['fast']}", f),
                              _line("ema_cross", p, "slow", f"EMA {p['slow']}", s)])


def _c_ema_trend(ctx: Ctx, p: dict) -> Result:
    e = ctx.ema(p["length"])
    sig = {"above": ind.gt(ctx.c, e), "below": ind.lt(ctx.c, e)}
    return Result(sig, valid=~np.isnan(e), lines=[_line("ema_trend", p, "", f"EMA {p['length']}", e)])


def _c_supertrend(ctx: Ctx, p: dict) -> Result:
    line, d = ind.supertrend(ctx.h, ctx.l, ctx.c, p["atr_len"], p["mult"])
    pd_ = ind.shift(d, 1, 0.0)
    up, dn = d == 1.0, d == -1.0
    sig = {"flip_up": up & (pd_ == -1.0), "flip_down": dn & (pd_ == 1.0), "up": up, "down": dn}
    return Result(sig, valid=~np.isnan(line), lines=[
        _line("supertrend", p, "up", "Supertrend naik", np.where(up, line, np.nan)),
        _line("supertrend", p, "down", "Supertrend turun", np.where(dn, line, np.nan)),
    ])


def _c_adx(ctx: Ctx, p: dict) -> Result:
    a, pdi, mdi = ind.adx(ctx.h, ctx.l, ctx.c, p["length"])
    thr = float(p["threshold"])
    sig = {"strong": ind.gt(a, thr), "weak": ind.lt(a, thr),
           "di_bull": ind.gt(pdi, mdi) & ind.gt(a, thr), "di_bear": ind.gt(mdi, pdi) & ind.gt(a, thr)}
    return Result(sig, valid=~np.isnan(a), lines=[_line("adx", p, "adx", f"ADX {p['length']}", a, "lower"),
                              _line("adx", p, "pdi", "+DI", pdi, "lower"),
                              _line("adx", p, "mdi", "-DI", mdi, "lower")])


def _c_donchian(ctx: Ctx, p: dict) -> Result:
    n = p["length"]
    hi = ind.shift(ind.rolling_max(ctx.h, n))     # channel of the PREVIOUS n bars
    lo = ind.shift(ind.rolling_min(ctx.l, n))
    sig = {"break_up": ind.gt(ctx.c, hi), "break_down": ind.lt(ctx.c, lo)}
    return Result(sig, valid=~np.isnan(hi), lines=[_line("donchian_breakout", p, "upper", f"Donchian {n} atas", hi),
                              _line("donchian_breakout", p, "lower", f"Donchian {n} bawah", lo)])


def htf_series(t: np.ndarray, c: np.ndarray, timeframe: str, htf: str, length: int) -> np.ndarray:
    """Fallback when no higher-TF klines were loaded: resample the chart bars.

    A higher-timeframe bar counts once the chart bar that ends exactly at its close exists;
    until then the previous closed value is used (no partial bar, no repaint).
    """
    H, tf_s = TF_SECONDS[htf], TF_SECONDS[timeframe]
    off = 4 * 86400 if htf == "1w" else 0        # Binance weeks start Monday 00:00 UTC
    bucket = (t - off) // H
    complete = (t + tf_s) == (bucket + 1) * H + off
    idx = np.flatnonzero(complete)
    out = np.full(len(c), np.nan)
    if len(idx) == 0:
        return out
    e = ind.ema(c[idx], length)
    cnt = np.cumsum(complete)
    has = cnt > 0
    out[has] = e[cnt[has] - 1]
    return out


def htf_align(t: np.ndarray, timeframe: str, htf_t: np.ndarray, htf_c: np.ndarray, htf: str,
              length: int) -> np.ndarray:
    """EMA on separately fetched, CLOSED higher-TF bars, mapped to each chart bar: a chart bar
    closing at C sees the latest higher-TF bar whose close time is <= C (never a later one)."""
    out = np.full(len(t), np.nan)
    if len(htf_t) == 0:
        return out
    e = ind.ema(np.asarray(htf_c, dtype=float), length)
    htf_close = np.asarray(htf_t, dtype=np.int64) + TF_SECONDS[htf]
    j = np.searchsorted(htf_close, t + TF_SECONDS[timeframe], side="right") - 1
    ok = j >= 0
    out[ok] = e[j[ok]]
    return out


def htf_bars_needed(p: dict, timeframe: str, chart_bars: int) -> int:
    """Higher-TF bars to fetch for an htf_ema over ``chart_bars`` chart bars (3x length warm-up)."""
    span = -(-chart_bars * TF_SECONDS[timeframe] // TF_SECONDS[p["htf"]])
    return int(min(1499, span + 3 * p["length"] + 2))


def _c_htf_ema(ctx: Ctx, p: dict) -> Result:
    hdf = ctx.htf.get(p["htf"])
    if hdf is not None and len(hdf):
        e = htf_align(ctx.t, ctx.timeframe, hdf["t"].to_numpy(dtype=np.int64), hdf["c"].to_numpy(dtype=float),
                      p["htf"], p["length"])
    else:
        e = htf_series(ctx.t, ctx.c, ctx.timeframe, p["htf"], p["length"])
    sig = {"above": ind.gt(ctx.c, e), "below": ind.lt(ctx.c, e)}
    return Result(sig, valid=~np.isnan(e), lines=[_line("htf_ema", p, "", f"EMA {p['length']} ({p['htf']})", e)])


# ── momentum ─────────────────────────────────────────────────────────────

def _c_rsi(ctx: Ctx, p: dict) -> Result:
    r = ind.rsi(ctx.c, p["length"])
    lo, hi = float(p["lower"]), float(p["upper"])
    lo_a, hi_a, mid = np.full(ctx.n, lo), np.full(ctx.n, hi), np.full(ctx.n, 50.0)
    sig = {"cross_up_lower": ind.cross_over(r, lo_a), "cross_down_upper": ind.cross_under(r, hi_a),
           "below_lower": ind.lt(r, lo), "above_upper": ind.gt(r, hi),
           "above_50": ind.gt(r, mid), "below_50": ind.lt(r, mid)}
    return Result(sig, valid=~np.isnan(r), lines=[_line("rsi", p, "", f"RSI {p['length']}", r, "lower")])


def _c_macd(ctx: Ctx, p: dict) -> Result:
    m, s, hist = ind.macd(ctx.c, p["fast"], p["slow"], p["signal"])
    sig = {"cross_up": ind.cross_over(m, s), "cross_down": ind.cross_under(m, s),
           "hist_pos": ind.gt(hist, 0.0), "hist_neg": ind.lt(hist, 0.0)}
    return Result(sig, valid=~np.isnan(s), lines=[_line("macd", p, "macd", "MACD", m, "lower"),
                              _line("macd", p, "signal", "Signal", s, "lower"),
                              _line("macd", p, "hist", "Histogram", hist, "lower")])


# ── volatility ───────────────────────────────────────────────────────────

def _c_bollinger(ctx: Ctx, p: dict) -> Result:
    n, k = p["length"], float(p["mult"])
    basis, sd = ind.sma(ctx.c, n), ind.stdev(ctx.c, n)
    up, lo = basis + k * sd, basis - k * sd
    sig = {"break_up": ind.cross_over(ctx.c, up), "break_down": ind.cross_under(ctx.c, lo),
           "revert_long": ind.cross_over(ctx.c, lo), "revert_short": ind.cross_under(ctx.c, up),
           "below_lower": ind.lt(ctx.c, lo), "above_upper": ind.gt(ctx.c, up)}
    return Result(sig, valid=~np.isnan(basis), lines=[_line("bollinger", p, "upper", "BB atas", up),
                              _line("bollinger", p, "basis", "BB tengah", basis),
                              _line("bollinger", p, "lower", "BB bawah", lo)])


def _c_atr_filter(ctx: Ctx, p: dict) -> Result:
    a = ctx.atr(p["length"])
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = 100.0 * a / ctx.c
    avg = ind.sma(a, 50)
    sig = {"in_range": ind.gt(pct, float(p["min_pct"]) - 1e-12) & ind.lt(pct, float(p["max_pct"]) + 1e-12),
           "expanding": ind.gt(a, avg), "contracting": ind.lt(a, avg)}
    return Result(sig, valid=~np.isnan(avg), lines=[_line("atr_filter", p, "", f"ATR {p['length']} (%)", pct, "lower")])


# ── volume ───────────────────────────────────────────────────────────────

def _c_volume_spike(ctx: Ctx, p: dict) -> Result:
    avg = ind.shift(ind.sma(ctx.v, p["length"]))     # average of the previous bars
    spike = ind.gt(ctx.v, float(p["mult"]) * avg)
    sig = {"spike": spike, "spike_up": spike & (ctx.c > ctx.o), "spike_down": spike & (ctx.c < ctx.o)}
    return Result(sig, valid=~np.isnan(avg))


# ── registry ─────────────────────────────────────────────────────────────

def _p_int(key, label, default, lo, hi, step=1) -> Param:
    return Param(key, label, "int", default, lo, hi, step)


def _p_float(key, label, default, lo, hi, step) -> Param:
    return Param(key, label, "float", default, lo, hi, step)


def _p_choice(key, label, default, choices) -> Param:
    return Param(key, label, "choice", default, choices=tuple(choices))


_SWING = _p_int("swing_len", "Panjang swing", 5, 2, 30)

BLOCKS: dict[str, Block] = {}


def _reg(b: Block) -> None:
    assert b.category in CATEGORIES and b.overlay in ("price", "pane", None)
    BLOCKS[b.id] = b


_reg(Block(
    "order_block", "Order Block", "smc",
    "Zona candle terakhir berlawanan sebelum dorongan kuat yang menembus struktur. Sinyal saat harga "
    "kembali ke zona.",
    (_SWING, _p_float("displacement_atr", "Minimal badan candle dorongan (x ATR)", 0.7, 0.0, 3.0, 0.1),
     _p_choice("mitigation", "Zona batal saat", "close", ["wick", "close"])),
    (Signal("bull_retest", "Harga kembali ke OB bullish", "long"),
     Signal("bear_retest", "Harga kembali ke OB bearish", "short"),
     Signal("bull_created", "OB bullish baru terbentuk", "long"),
     Signal("bear_created", "OB bearish baru terbentuk", "short")),
    ("entry", "filter"), "price", _c_order_block, lambda p, tf: 3 * p["swing_len"] + 20))

_reg(Block(
    "fvg", "Fair Value Gap", "smc",
    "Celah harga 3 candle (imbalance). Terbentuk saat candle ketiga tutup; sinyal saat harga kembali "
    "mengisi celah.",
    (_p_float("min_gap_atr", "Minimal lebar celah (x ATR)", 0.2, 0.0, 3.0, 0.05),
     _p_choice("entry_at", "Sinyal saat harga sampai", "edge", ["edge", "mid"]),
     _p_choice("mitigation", "Celah dianggap terisi saat", "wick", ["wick", "close"])),
    (Signal("bull_retest", "Harga kembali ke FVG bullish", "long"),
     Signal("bear_retest", "Harga kembali ke FVG bearish", "short"),
     Signal("bull_created", "FVG bullish baru terbentuk", "long"),
     Signal("bear_created", "FVG bearish baru terbentuk", "short")),
    ("entry", "filter"), "price", _c_fvg, lambda p, tf: 20))

_reg(Block(
    "market_structure", "Struktur pasar (BOS/CHoCH)", "smc",
    "Break of Structure searah tren dan Change of Character saat tren berbalik, dari swing yang "
    "sudah terkonfirmasi.",
    (_SWING, _p_choice("break_on", "Tembus dihitung dari", "close", ["close", "wick"])),
    (Signal("bos_bull", "BOS bullish", "long"), Signal("bos_bear", "BOS bearish", "short"),
     Signal("choch_bull", "CHoCH bullish", "long"), Signal("choch_bear", "CHoCH bearish", "short"),
     Signal("break_bull", "BOS atau CHoCH bullish", "long"),
     Signal("break_bear", "BOS atau CHoCH bearish", "short"),
     Signal("trend_up", "Struktur sedang naik", "long"), Signal("trend_down", "Struktur sedang turun", "short")),
    ("entry", "filter"), "price", _c_structure, lambda p, tf: 3 * p["swing_len"] + 10))

_reg(Block(
    "liquidity_sweep", "Liquidity sweep", "smc",
    "Ekor candle menembus swing high/low terakhir lalu candle tutup kembali di dalam: tanda stop "
    "diambil lalu harga berbalik.",
    (_SWING,),
    (Signal("sweep_low", "Sweep di bawah swing low", "long"),
     Signal("sweep_high", "Sweep di atas swing high", "short")),
    ("entry", "filter"), "price", _c_sweep, lambda p, tf: 3 * p["swing_len"] + 10))

_reg(Block(
    "ema_cross", "EMA cross", "tren",
    "EMA cepat memotong EMA lambat.",
    (_p_int("fast", "EMA cepat", 9, 2, 200), _p_int("slow", "EMA lambat", 21, 3, 400)),
    (Signal("cross_up", "EMA cepat memotong ke atas", "long"),
     Signal("cross_down", "EMA cepat memotong ke bawah", "short"),
     Signal("fast_above", "EMA cepat di atas EMA lambat", "long"),
     Signal("fast_below", "EMA cepat di bawah EMA lambat", "short")),
    ("entry", "filter"), "price", _c_ema_cross, lambda p, tf: 3 * p["slow"]))

_reg(Block(
    "ema_trend", "Tren EMA", "tren",
    "Harga di atas atau di bawah EMA. Paling sering dipakai sebagai filter arah.",
    (_p_int("length", "Panjang EMA", 200, 5, 400),),
    (Signal("above", "Di atas EMA", "long"), Signal("below", "Di bawah EMA", "short")),
    ("entry", "filter"), "price", _c_ema_trend, lambda p, tf: 3 * p["length"]))

_reg(Block(
    "supertrend", "Supertrend", "tren",
    "Garis tren berbasis ATR. Sinyal saat arah berbalik.",
    (_p_int("atr_len", "Panjang ATR", 10, 2, 100), _p_float("mult", "Pengali ATR", 3.0, 0.5, 10.0, 0.1)),
    (Signal("flip_up", "Supertrend berbalik naik", "long"), Signal("flip_down", "Supertrend berbalik turun", "short"),
     Signal("up", "Supertrend naik", "long"), Signal("down", "Supertrend turun", "short")),
    ("entry", "filter"), "price", _c_supertrend, lambda p, tf: 3 * p["atr_len"]))

_reg(Block(
    "adx", "ADX (kekuatan tren)", "tren",
    "Mengukur kuat lemahnya tren, bukan arahnya. Dipakai untuk menyaring pasar yang datar.",
    (_p_int("length", "Panjang ADX", 14, 5, 50), _p_float("threshold", "Batas tren kuat", 25.0, 5.0, 60.0, 1.0)),
    (Signal("strong", "Tren kuat (ADX di atas batas)", "any"), Signal("weak", "Tren lemah (ADX di bawah batas)", "any"),
     Signal("di_bull", "Tren kuat dan +DI di atas -DI", "long"),
     Signal("di_bear", "Tren kuat dan -DI di atas +DI", "short")),
    ("filter",), "pane", _c_adx, lambda p, tf: 6 * p["length"]))

_reg(Block(
    "donchian_breakout", "Donchian breakout", "tren",
    "Harga tutup di atas high tertinggi atau di bawah low terendah N bar sebelumnya (gaya turtle).",
    (_p_int("length", "Panjang channel", 20, 5, 200),),
    (Signal("break_up", "Tembus ke atas channel", "long"), Signal("break_down", "Tembus ke bawah channel", "short")),
    ("entry", "filter"), "price", _c_donchian, lambda p, tf: p["length"] + 1))


def _htf_warmup(p: dict, tf: str) -> int:
    """Chart warm-up for htf_ema is small: its higher-TF klines are fetched separately
    (htf_bars_needed). Only the resampling fallback needs more, and that is warned about."""
    return 1


_reg(Block(
    "htf_ema", "EMA timeframe besar", "tren",
    "Tren EMA dari timeframe yang lebih besar, hanya dari candle besar yang sudah tutup.",
    (_p_choice("htf", "Timeframe besar", "1d", ["1h", "4h", "1d", "1w"]), _p_int("length", "Panjang EMA", 50, 5, 200)),
    (Signal("above", "Di atas EMA timeframe besar", "long"), Signal("below", "Di bawah EMA timeframe besar", "short")),
    ("filter",), "price", _c_htf_ema, _htf_warmup))

_reg(Block(
    "rsi", "RSI", "momentum",
    "Relative Strength Index: level jenuh beli/jual dan persilangan level.",
    (_p_int("length", "Panjang RSI", 14, 2, 100), _p_float("lower", "Batas bawah", 30.0, 5.0, 50.0, 1.0),
     _p_float("upper", "Batas atas", 70.0, 50.0, 95.0, 1.0)),
    (Signal("cross_up_lower", "RSI naik melewati batas bawah", "long"),
     Signal("cross_down_upper", "RSI turun melewati batas atas", "short"),
     Signal("below_lower", "RSI di bawah batas bawah", "any"), Signal("above_upper", "RSI di atas batas atas", "any"),
     Signal("above_50", "RSI di atas 50", "any"), Signal("below_50", "RSI di bawah 50", "any")),
    ("entry", "filter"), "pane", _c_rsi, lambda p, tf: 3 * p["length"]))

_reg(Block(
    "macd", "MACD", "momentum",
    "Persilangan garis MACD dan signal, serta tanda histogram.",
    (_p_int("fast", "EMA cepat", 12, 2, 100), _p_int("slow", "EMA lambat", 26, 3, 200),
     _p_int("signal", "Signal", 9, 2, 50)),
    (Signal("cross_up", "MACD memotong signal ke atas", "long"),
     Signal("cross_down", "MACD memotong signal ke bawah", "short"),
     Signal("hist_pos", "Histogram positif", "long"), Signal("hist_neg", "Histogram negatif", "short")),
    ("entry", "filter"), "pane", _c_macd, lambda p, tf: 3 * (p["slow"] + p["signal"])))

_reg(Block(
    "bollinger", "Bollinger Bands", "volatilitas",
    "Pita deviasi standar di sekitar SMA: breakout keluar pita atau kembali ke dalam (mean reversion).",
    (_p_int("length", "Panjang", 20, 5, 200), _p_float("mult", "Pengali deviasi", 2.0, 0.5, 5.0, 0.1)),
    (Signal("break_up", "Tutup menembus pita atas", "long"), Signal("break_down", "Tutup menembus pita bawah", "short"),
     Signal("revert_long", "Kembali masuk dari bawah pita", "long"),
     Signal("revert_short", "Kembali masuk dari atas pita", "short"),
     Signal("below_lower", "Di bawah pita bawah", "any"), Signal("above_upper", "Di atas pita atas", "any")),
    ("entry", "filter"), "price", _c_bollinger, lambda p, tf: p["length"] + 1))

_reg(Block(
    "atr_filter", "Filter ATR", "volatilitas",
    "Menyaring volatilitas: ATR sebagai persen harga harus di dalam rentang, atau sedang membesar.",
    (_p_int("length", "Panjang ATR", 14, 2, 100), _p_float("min_pct", "ATR minimal (%)", 0.3, 0.0, 20.0, 0.1),
     _p_float("max_pct", "ATR maksimal (%)", 8.0, 0.1, 50.0, 0.1)),
    (Signal("in_range", "ATR di dalam rentang", "any"), Signal("expanding", "ATR membesar (di atas rata-rata 50)", "any"),
     Signal("contracting", "ATR mengecil (di bawah rata-rata 50)", "any")),
    ("filter",), "pane", _c_atr_filter, lambda p, tf: max(3 * p["length"], 60)))

_reg(Block(
    "volume_spike", "Lonjakan volume", "volume",
    "Volume candle jauh di atas rata-rata volume sebelumnya.",
    (_p_int("length", "Panjang rata-rata", 20, 5, 200), _p_float("mult", "Kelipatan rata-rata", 2.0, 1.1, 10.0, 0.1)),
    (Signal("spike", "Volume melonjak", "any"), Signal("spike_up", "Volume melonjak, candle naik", "long"),
     Signal("spike_down", "Volume melonjak, candle turun", "short")),
    ("entry", "filter"), None, _c_volume_spike, lambda p, tf: p["length"] + 1))


def get_block(block_id: str) -> Optional[Block]:
    return BLOCKS.get(block_id)


def compute(block_id: str, ctx: Ctx, params: dict) -> Result:
    return BLOCKS[block_id].compute(ctx, params)
