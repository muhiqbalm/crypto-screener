"""Built-in Studio presets: ready StrategySpecs with Indonesian names and descriptions.

They are starting points for exploring, not validated strategies.
"""
from __future__ import annotations

from .spec import normalize


def _c(block: str, signal: str, **params) -> dict:
    return {"block": block, "signal": signal, "params": params}


def _exit(sl=("atr", 1.5), tp=("rr", 2.0), opposite=True, max_bars=None) -> dict:
    return {"sl": {"type": sl[0], "value": sl[1]},
            "tp": {"type": tp[0], "value": tp[1]} if tp[0] != "none" else {"type": "none", "value": None},
            "opposite_signal": opposite, "max_bars": max_bars}


_COSTS = {"fee_bps": 5, "slippage_bps": 2}

_RAW = [
    {
        "id": "ob_trend", "name": "Order Block + tren EMA 200",
        "description": "Masuk saat harga kembali ke Order Block yang searah tren (harga di atas EMA 200 untuk "
                       "long, di bawah untuk short). Stop 1,5 ATR, target 2R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("order_block", "bull_retest")],
                     "entry_short": [_c("order_block", "bear_retest")],
                     "filters_long": [_c("ema_trend", "above", length=200)],
                     "filters_short": [_c("ema_trend", "below", length=200)],
                     "exit": _exit(), "costs": _COSTS},
    },
    {
        "id": "fvg_bos", "name": "FVG retest + BOS",
        "description": "Masuk saat harga kembali ke Fair Value Gap, hanya kalau struktur terakhir sudah tembus "
                       "searah (BOS/CHoCH bullish untuk long, bearish untuk short). Stop 1,5 ATR, target 2R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("fvg", "bull_retest")],
                     "entry_short": [_c("fvg", "bear_retest")],
                     "filters_long": [_c("market_structure", "trend_up")],
                     "filters_short": [_c("market_structure", "trend_down")],
                     "exit": _exit(), "costs": _COSTS},
    },
    {
        "id": "sweep_reversal", "name": "Liquidity sweep reversal",
        "description": "Ekor candle mengambil stop di bawah swing low lalu tutup kembali di atasnya (atau "
                       "kebalikannya untuk short), searah tren EMA 200. Stop 1,5 ATR, target 2R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("liquidity_sweep", "sweep_low")],
                     "entry_short": [_c("liquidity_sweep", "sweep_high")],
                     "filters_long": [_c("ema_trend", "above", length=200)],
                     "filters_short": [_c("ema_trend", "below", length=200)],
                     "exit": _exit(), "costs": _COSTS},
    },
    {
        "id": "supertrend_adx", "name": "Supertrend + ADX",
        "description": "Ikut tren saat Supertrend berbalik arah dan ADX menunjukkan tren kuat (di atas 25). "
                       "Tanpa target: keluar saat stop 2 ATR kena atau sinyal berlawanan muncul.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("supertrend", "flip_up")],
                     "entry_short": [_c("supertrend", "flip_down")],
                     "filters_long": [_c("adx", "strong")],
                     "filters_short": [_c("adx", "strong")],
                     "exit": _exit(sl=("atr", 2.0), tp=("none", None)), "costs": _COSTS},
    },
    {
        "id": "ema_cross_volume", "name": "EMA 9/21 + lonjakan volume",
        "description": "Candle naik dengan volume melonjak (1,8x rata-rata) saat EMA 9 di atas EMA 21, atau "
                       "kebalikannya untuk short. Stop 1,5 ATR, target 2R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("volume_spike", "spike_up", mult=1.8)],
                     "entry_short": [_c("volume_spike", "spike_down", mult=1.8)],
                     "filters_long": [_c("ema_cross", "fast_above", fast=9, slow=21)],
                     "filters_short": [_c("ema_cross", "fast_below", fast=9, slow=21)],
                     "exit": _exit(), "costs": _COSTS},
    },
    {
        "id": "donchian_turtle", "name": "Donchian breakout (turtle)",
        "description": "Gaya turtle: masuk saat harga tutup di atas high 20 bar terakhir (atau di bawah low "
                       "20 bar untuk short). Tanpa target, stop 2 ATR, keluar saat breakout berlawanan.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("donchian_breakout", "break_up", length=20)],
                     "entry_short": [_c("donchian_breakout", "break_down", length=20)],
                     "exit": _exit(sl=("atr", 2.0), tp=("none", None)), "costs": _COSTS},
    },
    {
        "id": "rsi_bb_reversion", "name": "RSI mean reversion + Bollinger",
        "description": "Pasar datar (ADX di bawah 25): long saat harga kembali masuk dari bawah pita Bollinger "
                       "dengan RSI masih di bawah 50, short kebalikannya. Target pendek 1,5R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("bollinger", "revert_long")],
                     "entry_short": [_c("bollinger", "revert_short")],
                     "filters_long": [_c("rsi", "below_50"), _c("adx", "weak")],
                     "filters_short": [_c("rsi", "above_50"), _c("adx", "weak")],
                     "exit": _exit(tp=("rr", 1.5), opposite=False), "costs": _COSTS},
    },
    {
        "id": "macd_ema200", "name": "MACD + EMA 200",
        "description": "MACD memotong garis signal searah tren EMA 200 (di atas untuk long, di bawah untuk "
                       "short). Stop 1,5 ATR, target 2R.",
        "strategy": {"direction": "both",
                     "entry_long": [_c("macd", "cross_up")],
                     "entry_short": [_c("macd", "cross_down")],
                     "filters_long": [_c("ema_trend", "above", length=200)],
                     "filters_short": [_c("ema_trend", "below", length=200)],
                     "exit": _exit(), "costs": _COSTS},
    },
]


def presets() -> list[dict]:
    """Every preset with a fully normalised strategy (all params filled)."""
    return [{"id": p["id"], "name": p["name"], "description": p["description"],
             "strategy": normalize(p["strategy"])} for p in _RAW]
