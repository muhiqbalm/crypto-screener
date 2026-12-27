"""StrategySpec validation and normalisation (Indonesian error messages).

``normalize(spec, timeframe)`` returns a clean copy with every block's params filled
from the catalog defaults, or raises SpecError (the API turns it into a 422).
"""
from __future__ import annotations

import math
from typing import Any, Optional

from .blocks import BLOCKS, TF_SECONDS, TIMEFRAMES

MAX_CONDITIONS = 6
MAX_OVERLAY_BLOCKS = 8
SIDES = ("long", "short")
SL_TYPES = ("atr", "percent", "swing")
TP_TYPES = ("rr", "atr", "percent", "none")
_LIST_LABEL = {"entry_long": "Syarat masuk long", "entry_short": "Syarat masuk short",
               "filters_long": "Filter long", "filters_short": "Filter short"}
_VALUE_LIMITS = {
    ("sl", "atr"): (0.1, 20.0), ("sl", "percent"): (0.05, 50.0), ("sl", "swing"): (0.0, 5.0),
    ("tp", "rr"): (0.1, 20.0), ("tp", "atr"): (0.1, 50.0), ("tp", "percent"): (0.05, 200.0),
}


class SpecError(ValueError):
    """Invalid strategy; the message is user-facing Indonesian."""


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(float(v)):
        return float(v)
    return None


def _param_value(block, param, raw: Any, where: str) -> Any:
    label = f"{where}: parameter '{param.label}' ({param.key})"
    if param.type == "bool":
        if not isinstance(raw, bool):
            raise SpecError(f"{label} harus true atau false.")
        return raw
    if param.type == "choice":
        if raw not in (param.choices or ()):
            raise SpecError(f"{label} harus salah satu dari: {', '.join(map(str, param.choices or ()))}.")
        return raw
    x = _num(raw)
    if x is None:
        raise SpecError(f"{label} harus berupa angka.")
    if param.type == "int":
        if x != int(x):
            raise SpecError(f"{label} harus bilangan bulat.")
        x = int(x)
    if param.min is not None and x < param.min or param.max is not None and x > param.max:
        raise SpecError(f"{label} harus di antara {_fmt(param.min)} dan {_fmt(param.max)}.")
    return x


def _fmt(v: Optional[float]) -> str:
    if v is None:
        return "-"
    return str(int(v)) if float(v).is_integer() else str(v)


def _condition(raw: Any, list_name: str, idx: int, side: str, timeframe: Optional[str]) -> dict:
    where = f"{_LIST_LABEL[list_name]} #{idx + 1}"
    if not isinstance(raw, dict):
        raise SpecError(f"{where} harus berupa objek {{block, signal, params}}.")
    extra = set(raw) - {"block", "signal", "params"}
    if extra:
        raise SpecError(f"{where}: kolom tidak dikenal: {', '.join(sorted(extra))}.")
    bid = raw.get("block")
    block = BLOCKS.get(bid) if isinstance(bid, str) else None
    if block is None:
        raise SpecError(f"{where}: blok '{bid}' tidak dikenal.")
    where = f"{where} ({block.name})"
    role = "filter" if list_name.startswith("filters") else "entry"
    if role not in block.roles:
        raise SpecError(f"{where}: blok ini hanya bisa dipakai sebagai "
                        f"{' / '.join('filter' if r == 'filter' else 'syarat masuk' for r in block.roles)}.")
    sig = block.signal(raw.get("signal")) if isinstance(raw.get("signal"), str) else None
    if sig is None:
        raise SpecError(f"{where}: sinyal '{raw.get('signal')}' tidak dikenal untuk blok ini.")
    if sig.side not in ("any", side):
        raise SpecError(f"{where}: sinyal '{sig.label}' untuk sisi {sig.side}, tidak bisa dipakai di sisi {side}.")
    params_in = raw.get("params") or {}
    if not isinstance(params_in, dict):
        raise SpecError(f"{where}: params harus berupa objek.")
    unknown = [k for k in params_in if block.param(k) is None]
    if unknown:
        raise SpecError(f"{where}: parameter tidak dikenal: {', '.join(map(str, unknown))}.")
    params = block.defaults()
    for k, v in params_in.items():
        params[k] = _param_value(block, block.param(k), v, where)
    _cross_check(block.id, params, where, timeframe)
    return {"block": block.id, "signal": sig.id, "params": params}


def _cross_check(bid: str, p: dict, where: str, timeframe: Optional[str]) -> None:
    if bid in ("ema_cross", "macd") and p["fast"] >= p["slow"]:
        raise SpecError(f"{where}: EMA cepat harus lebih kecil dari EMA lambat.")
    if bid == "rsi" and p["lower"] >= p["upper"]:
        raise SpecError(f"{where}: batas bawah RSI harus lebih kecil dari batas atas.")
    if bid == "atr_filter" and p["min_pct"] >= p["max_pct"]:
        raise SpecError(f"{where}: ATR minimal harus lebih kecil dari ATR maksimal.")
    if bid == "htf_ema" and timeframe and TF_SECONDS[p["htf"]] <= TF_SECONDS[timeframe]:
        raise SpecError(f"{where}: timeframe besar ({p['htf']}) harus lebih besar dari timeframe chart ({timeframe}).")


def _exit(raw: Any) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SpecError("Bagian exit harus berupa objek.")
    extra = set(raw) - {"sl", "tp", "opposite_signal", "max_bars"}
    if extra:
        raise SpecError(f"Exit: kolom tidak dikenal: {', '.join(sorted(extra))}.")
    out: dict[str, Any] = {}
    for part, types, default in (("sl", SL_TYPES, {"type": "atr", "value": 1.5}),
                                 ("tp", TP_TYPES, {"type": "rr", "value": 2.0})):
        v = raw.get(part, default)
        name = "Stop loss" if part == "sl" else "Take profit"
        if not isinstance(v, dict) or v.get("type") not in types:
            raise SpecError(f"{name}: type harus salah satu dari {', '.join(types)}.")
        if part == "tp" and v["type"] == "none":
            out[part] = {"type": "none", "value": None}
            continue
        x = _num(v.get("value"))
        lo, hi = _VALUE_LIMITS[(part, v["type"])]
        if x is None or x < lo or x > hi:
            raise SpecError(f"{name} ({v['type']}): value harus angka di antara {_fmt(lo)} dan {_fmt(hi)}.")
        out[part] = {"type": v["type"], "value": x}
    opp = raw.get("opposite_signal", True)
    if not isinstance(opp, bool):
        raise SpecError("Exit: opposite_signal harus true atau false.")
    mb = raw.get("max_bars")
    if mb is not None:
        x = _num(mb)
        if x is None or x != int(x) or not 1 <= x <= 1000:
            raise SpecError("Exit: max_bars harus bilangan bulat 1 sampai 1000, atau null.")
        mb = int(x)
    out["opposite_signal"], out["max_bars"] = opp, mb
    return out


def _costs(raw: Any) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise SpecError("Bagian costs harus berupa objek.")
    extra = set(raw) - {"fee_bps", "slippage_bps"}
    if extra:
        raise SpecError(f"Biaya: kolom tidak dikenal: {', '.join(sorted(extra))}.")
    out = {}
    for k, default, hi, label in (("fee_bps", 5, 100, "Fee"), ("slippage_bps", 2, 100, "Slippage")):
        x = _num(raw.get(k, default))
        if x is None or x < 0 or x > hi:
            raise SpecError(f"{label} (bps) harus angka 0 sampai {hi}.")
        out[k] = x
    return out


def normalize(spec: Any, timeframe: Optional[str] = None) -> dict:
    """Validate a StrategySpec and fill defaults. Raises SpecError (Indonesian)."""
    if not isinstance(spec, dict):
        raise SpecError("Strategi harus berupa objek.")
    allowed = {"direction", "entry_long", "entry_short", "filters_long", "filters_short", "exit", "costs"}
    extra = set(spec) - allowed
    if extra:
        raise SpecError(f"Strategi: kolom tidak dikenal: {', '.join(sorted(extra))}.")
    if timeframe is not None and timeframe not in TIMEFRAMES:
        raise SpecError(f"Timeframe harus salah satu dari: {', '.join(TIMEFRAMES)}.")
    direction = spec.get("direction", "both")
    if direction not in ("long", "short", "both"):
        raise SpecError("Arah (direction) harus long, short, atau both.")
    out: dict[str, Any] = {"direction": direction}
    for side in SIDES:
        for prefix in ("entry", "filters"):
            name = f"{prefix}_{side}"
            raw = spec.get(name) or []
            if not isinstance(raw, list):
                raise SpecError(f"{_LIST_LABEL[name]} harus berupa daftar.")
            if len(raw) > MAX_CONDITIONS:
                raise SpecError(f"{_LIST_LABEL[name]}: maksimal {MAX_CONDITIONS} syarat.")
            out[name] = [_condition(c, name, i, side, timeframe) for i, c in enumerate(raw)]
    need = [s for s in SIDES if direction in (s, "both")]
    for s in need:
        if not out[f"entry_{s}"]:
            raise SpecError(f"{_LIST_LABEL['entry_' + s]} belum diisi: minimal satu syarat masuk.")
    out["exit"] = _exit(spec.get("exit"))
    out["costs"] = _costs(spec.get("costs"))
    return out


def used_blocks(spec: dict) -> list[tuple[str, dict]]:
    """Unique (block_id, params) pairs of a normalised spec, in first-use order."""
    seen, out = set(), []
    for name in ("entry_long", "filters_long", "entry_short", "filters_short"):
        for c in spec.get(name, []):
            key = (c["block"], tuple(sorted(c["params"].items())))
            if key not in seen:
                seen.add(key)
                out.append((c["block"], c["params"]))
    return out


def normalize_overlays(raw: Any, timeframe: Optional[str] = None) -> list[dict]:
    """Validate the indicator list of /studio/overlays: ``[{block, params}]`` -> ``[{block, params}]``
    with every param filled from the catalog defaults. Only blocks that draw something
    (catalog ``overlay`` price/pane) are allowed; exact duplicates are dropped. Raises SpecError."""
    if not isinstance(raw, list):
        raise SpecError("Indikator harus berupa daftar.")
    if len(raw) > MAX_OVERLAY_BLOCKS:
        raise SpecError(f"Maksimal {MAX_OVERLAY_BLOCKS} indikator sekaligus.")
    if timeframe is not None and timeframe not in TIMEFRAMES:
        raise SpecError(f"Timeframe harus salah satu dari: {', '.join(TIMEFRAMES)}.")
    out: list[dict] = []
    seen: set = set()
    for i, item in enumerate(raw):
        where = f"Indikator #{i + 1}"
        if not isinstance(item, dict):
            raise SpecError(f"{where} harus berupa objek {{block, params}}.")
        extra = set(item) - {"block", "params"}
        if extra:
            raise SpecError(f"{where}: kolom tidak dikenal: {', '.join(sorted(map(str, extra)))}.")
        bid = item.get("block")
        block = BLOCKS.get(bid) if isinstance(bid, str) else None
        if block is None:
            raise SpecError(f"{where}: blok '{bid}' tidak dikenal.")
        where = f"{where} ({block.name})"
        if block.overlay is None:
            raise SpecError(f"{where}: blok ini tidak punya gambar di chart.")
        params_in = item.get("params") or {}
        if not isinstance(params_in, dict):
            raise SpecError(f"{where}: params harus berupa objek.")
        unknown = [k for k in params_in if block.param(k) is None]
        if unknown:
            raise SpecError(f"{where}: parameter tidak dikenal: {', '.join(map(str, unknown))}.")
        params = block.defaults()
        for k, v in params_in.items():
            params[k] = _param_value(block, block.param(k), v, where)
        _cross_check(block.id, params, where, timeframe)
        key = (block.id, tuple(sorted(params.items())))
        if key not in seen:
            seen.add(key)
            out.append({"block": block.id, "params": params})
    return out


def overlay_spec(blocks: list[dict]) -> dict:
    """A normalised indicator list as a minimal spec, so ``used_blocks`` / warm-up / HTF
    fetching work unchanged (no signals, no exit: nothing is backtested)."""
    return {"entry_long": [{"block": b["block"], "params": b["params"]} for b in blocks]}
