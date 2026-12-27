"""``studio_scan`` lab job: one strategy across many USD-M perps (worker child only).

Runs under the lab worker (never inside bmtm-api), symbol by symbol: fetch closed
klines (throttled, cached), evaluate, write the partial results so polling shows
progress, and stop early when the scan is cancelled.
"""
from __future__ import annotations

import logging
from typing import Optional

from src.lab import queue as q

from . import store
from . import klines
from .engine import load_ctx, scan_row
from .klines import SourceError, bmtm29, get_source
from .spec import SpecError, normalize

log = logging.getLogger("studio.scan")
MIN_BARS = 300
FETCH_CAP = 1499          # closed bars in ONE kline page (limit 1500 incl. the forming bar, weight 10)
TOP200_FETCH_CAP = 999    # top200: one limit-1000 page (weight 5) keeps the 200-symbol scan cheap
UNIVERSE_SIZES = {"top50": 50, "top100": 100, "top200": 200}


def resolve_universe(universe: str, src=None) -> list[dict]:
    """[{symbol, quote_volume_24h}] for a universe id, by 24h quote volume."""
    src = src or get_source()
    try:
        uni = src.universe()["symbols"]
    except SourceError:
        if universe != "bmtm29":
            raise
        uni = []
    if universe == "bmtm29":
        vol = {u["symbol"]: u.get("quote_volume_24h") for u in uni}
        syms = bmtm29()
        if vol:
            syms = [s for s in syms if s in vol] or syms
        out = [{"symbol": s, "quote_volume_24h": vol.get(s)} for s in syms]
        return sorted(out, key=lambda r: -(r["quote_volume_24h"] or 0.0))
    n = UNIVERSE_SIZES[universe]
    return [{"symbol": u["symbol"], "quote_volume_24h": u.get("quote_volume_24h")} for u in uni[:n]]


def fetch_cap(universe: str) -> int:
    return TOP200_FETCH_CAP if universe == "top200" else FETCH_CAP


def scan_symbol(src, symbol: str, timeframe: str, bars: int, spec: dict, universe: str = "top100") -> dict:
    """One symbol: a single kline page (warm-up included; for long warm-ups the tested window
    shrinks rather than costing a second request), plus higher-TF bars for htf_ema."""
    cap = fetch_cap(universe)
    shown = min(bars, cap)
    ctx = load_ctx(src, symbol, timeframe, shown, spec, max_fetch=cap)
    if ctx.n < MIN_BARS:
        raise SourceError(f"Data kurang dari {MIN_BARS} bar")
    return scan_row(ctx, spec, shown)


def execute(conn, job: dict, src=None) -> Optional[dict]:
    """Entry point from src.lab.runner. Uses the background weight lane (<= 200 of 300/min)."""
    prev = klines.get_lane()
    klines.set_lane("background")
    try:
        return _execute(conn, job, src)
    finally:
        klines.set_lane(prev)


def _execute(conn, job: dict, src=None) -> Optional[dict]:
    store.ensure_schema(conn)
    scan_id = int(job["ref_id"])
    row = conn.execute("SELECT * FROM studio_scans WHERE id=?", (scan_id,)).fetchone()
    if row is None or row["status"] not in store.ACTIVE:
        log.info("studio scan %s not active (%s); nothing to do", scan_id, row and row["status"])
        return None
    tf, bars = row["timeframe"], int(row["bars"])
    try:
        spec = normalize(store.loads(row["strategy_json"], {}), tf)
    except SpecError as e:
        store.finish(conn, scan_id, "error", str(e))
        return None
    src = src or get_source()
    try:
        symbols = resolve_universe(row["universe"], src)
    except SourceError as e:
        store.finish(conn, scan_id, "error", str(e))
        return None
    total = len(symbols)
    if not store.mark_running(conn, scan_id, total):
        return None
    results: list[dict] = []
    errors: list[dict] = []
    for k, item in enumerate(symbols, 1):
        if not store.is_active(conn, scan_id):
            log.info("studio scan %s cancelled after %s/%s", scan_id, k - 1, total)
            return {"cancelled": True, "done": k - 1}
        sym = item["symbol"]
        try:
            r = scan_symbol(src, sym, tf, bars, spec, row["universe"])
            results.append({"symbol": sym, "quote_volume_24h": item.get("quote_volume_24h"), **r})
        except SourceError as e:
            errors.append({"symbol": sym, "message": str(e)})
        except Exception as e:  # noqa: BLE001 - one bad symbol must not stop the scan
            log.exception("studio scan %s: %s failed", scan_id, sym)
            errors.append({"symbol": sym, "message": f"Gagal dihitung ({type(e).__name__})"})
        store.write_progress(conn, scan_id, k, results, errors)
        q.set_progress(conn, int(job["id"]), {"stage": "scan", "done": k, "total": total})
    store.finish(conn, scan_id, "done")
    return {"done": total, "results": len(results), "errors": len(errors)}
