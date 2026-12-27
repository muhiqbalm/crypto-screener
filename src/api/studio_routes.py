"""/api/v1/studio: Studio strategi (quick strategy tester + multi-symbol scanner).

Analysis only: never imports src.trading beyond the shared Lab auth dependency,
never touches orders, keys, the webhook or TRADING_* settings.

* ``/run`` is synchronous but bounded: <= 3000 bars, 15 s, 1 concurrent run per
  user (2 in total, on a dedicated 2-thread pool so the webhook's threadpool is
  never used) and 20 runs per minute per user.
* ``/overlays`` (indicator drawings for the Pasar chart) shares the /run limits, pool and
  JSON-bytes path; it computes the chosen blocks only (no signals, no backtest).
* Scans are queued as lab job ``studio_scan`` and run in the lab worker, never in
  this process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.lab import db as labdb
from src.studio import store
from src.studio.blocks import TIMEFRAMES
from src.studio.catalog import catalog as studio_catalog
from src.studio.engine import load_ctx, overlays_payload, run_payload
from src.studio.klines import Busy, SourceError, UnknownSymbol, get_source
from src.studio.spec import SpecError, normalize, normalize_overlays, overlay_spec

from .lab_auth import lab_user
from .lab_models import norm_symbol

log = logging.getLogger("studio.api")
router = APIRouter(prefix="/api/v1/studio", tags=["studio"])
Team = Annotated[dict, Depends(lab_user)]          # every logged-in team member (401 without a token)

RUN_TIMEOUT_S = 15.0
RUN_PER_MIN = 20
RUN_CONCURRENT_PER_USER = 1
RUN_CONCURRENT_TOTAL = 2
MIN_RUN_BARS = 100
UNIVERSE_TOP_MAX = 200

_pool = ThreadPoolExecutor(max_workers=RUN_CONCURRENT_TOTAL, thread_name_prefix="studio")


def _conn():
    conn = labdb.connect(check_same_thread=False)
    try:
        store.ensure_schema(conn)
        yield conn
    finally:
        conn.close()


Conn = Annotated[Any, Depends(_conn)]


def _uid(user: dict) -> str:
    return str((user.get("payload") or {}).get("sub") or "")


# ── request models + Indonesian 422 ──────────────────────────────────────

Timeframe = Literal["15m", "1h", "4h", "1d"]


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(max_length=40)
    timeframe: Timeframe
    bars: int = Field(1000, ge=200, le=3000)
    strategy: dict


class OverlaysRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(max_length=40)
    timeframe: Timeframe
    bars: int = Field(1000, ge=200, le=3000)
    blocks: list


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeframe: Timeframe
    universe: Literal["bmtm29", "top50", "top100", "top200"] = "top100"
    bars: int = Field(1000, ge=300, le=1500)
    strategy: dict


_FIELD = {"symbol": "Simbol", "timeframe": "Timeframe", "bars": "Jumlah bar", "strategy": "Strategi",
          "universe": "Universe", "blocks": "Indikator"}


def _err_text(e: dict) -> str:
    loc = [str(x) for x in e.get("loc", ()) if x != "body"]
    name = _FIELD.get(loc[0], loc[0]) if loc else "Data"
    t, ctx = e.get("type", ""), e.get("ctx") or {}
    if t == "missing":
        return f"{name} wajib diisi."
    if t == "extra_forbidden":
        return f"Kolom '{'.'.join(loc)}' tidak dikenal."
    if t == "greater_than_equal":
        return f"{name} minimal {ctx.get('ge')}."
    if t == "less_than_equal":
        return f"{name} maksimal {ctx.get('le')}."
    if t.startswith("int_"):
        return f"{name} harus bilangan bulat."
    if t == "string_too_long":
        return f"{name} terlalu panjang."
    if t.startswith("string_"):
        return f"{name} harus berupa teks."
    if t == "list_type":
        return f"{name} harus berupa daftar."
    if t in ("dict_type", "model_type", "model_attributes_type"):
        return f"{name} harus berupa objek."
    if t == "literal_error":
        return f"{name} harus salah satu dari: {str(ctx.get('expected', '')).replace(chr(39), '')}."
    return f"{name} tidak valid."


def _parse(model: type[BaseModel], body: Any) -> Any:
    if not isinstance(body, dict):
        raise HTTPException(422, "Body permintaan harus berupa objek JSON.")
    try:
        return model.model_validate(body)
    except ValidationError as e:
        raise HTTPException(422, " ".join(_err_text(x) for x in e.errors()[:3]))


def _spec(raw: dict, timeframe: str) -> dict:
    try:
        return normalize(raw, timeframe)
    except SpecError as e:
        raise HTTPException(422, str(e))


# ── /run limits ──────────────────────────────────────────────────────────

class RunToken:
    """One admitted /run: the user's slot can be freed early (504), the pool slot only when the
    worker thread really ends."""

    def __init__(self, uid: str) -> None:
        self.uid = uid
        self.user_held = True
        self.pool_held = True


class RunLimiter:
    """Per-user rate (sliding minute) + per-user and total concurrency, in-process.

    ``total`` counts busy pool threads (released only when the thread ends, so a slow
    background run is never double-booked); the per-user slot is released as soon as the
    caller gets its answer, including a 504."""

    def __init__(self, per_min: int = RUN_PER_MIN, per_user: int = RUN_CONCURRENT_PER_USER,
                 total: int = RUN_CONCURRENT_TOTAL) -> None:
        self.per_min, self.per_user, self.total = per_min, per_user, total
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = defaultdict(deque)
        self._running: dict[str, int] = defaultdict(int)
        self._busy = 0

    def acquire(self, uid: str) -> RunToken:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[uid]
            while hits and now - hits[0] >= 60.0:
                hits.popleft()
            if self._running[uid] >= self.per_user:
                raise HTTPException(429, "Uji sebelumnya masih berjalan. Tunggu sampai selesai.")
            if self._busy >= self.total:
                raise HTTPException(429, "Server sedang menjalankan uji lain. Coba lagi beberapa detik lagi.")
            if len(hits) >= self.per_min:
                raise HTTPException(429, f"Maksimal {self.per_min} uji per menit. Tunggu sebentar.")
            hits.append(now)
            self._running[uid] += 1
            self._busy += 1
            return RunToken(uid)

    def release_user(self, tok: RunToken) -> None:
        with self._lock:
            if tok.user_held:
                tok.user_held = False
                self._running[tok.uid] = max(0, self._running[tok.uid] - 1)

    def release(self, tok: RunToken) -> None:
        """The worker thread is done: free both slots."""
        self.release_user(tok)
        with self._lock:
            if tok.pool_held:
                tok.pool_held = False
                self._busy = max(0, self._busy - 1)

    def running(self, uid: str) -> int:
        with self._lock:
            return self._running[uid]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._running.clear()
            self._busy = 0


limiter = RunLimiter()


def json_bytes(obj: Any) -> bytes:
    """Compact JSON, built off the event loop (the API process also serves the live webhook)."""
    try:
        return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()
    except ValueError:                       # a stray NaN: fall back to the sanitising dumper
        return (labdb.dumps(obj) or "null").encode()


def _known_symbols(src) -> Optional[set]:
    """Symbols from a FRESH cached universe only; None means 'let the kline fetch decide'
    (Binance answers -1121 for an unknown symbol). Never fetches here: a 40-weight ticker call
    must not hold up a chart while a scan is using the budget."""
    cached = getattr(src, "cached_universe", None)
    uni = cached() if callable(cached) else None
    return {u["symbol"] for u in uni["symbols"]} if uni else None


def _do_run(tok: RunToken, symbol: str, timeframe: str, bars: int, spec: dict, deadline: float) -> bytes:
    try:
        src = get_source()
        known = _known_symbols(src)
        if known is not None and symbol not in known:
            raise UnknownSymbol(f"Simbol {symbol} tidak ditemukan di Binance USD-M (perp USDT yang aktif).")
        ctx = load_ctx(src, symbol, timeframe, bars, spec, deadline)
        if ctx.n < MIN_RUN_BARS:
            raise SourceError(f"Data {symbol} {timeframe} terlalu sedikit ({ctx.n} bar).")
        return json_bytes(run_payload(ctx, spec, symbol, bars, deadline))
    finally:
        limiter.release(tok)


def _do_overlays(tok: RunToken, symbol: str, timeframe: str, bars: int, blocks: list[dict],
                 deadline: float) -> bytes:
    try:
        src = get_source()
        known = _known_symbols(src)
        if known is not None and symbol not in known:
            raise UnknownSymbol(f"Simbol {symbol} tidak ditemukan di Binance USD-M (perp USDT yang aktif).")
        ctx = load_ctx(src, symbol, timeframe, bars, overlay_spec(blocks), deadline)
        if ctx.n < MIN_RUN_BARS:
            raise SourceError(f"Data {symbol} {timeframe} terlalu sedikit ({ctx.n} bar).")
        return json_bytes(overlays_payload(ctx, blocks, symbol, bars, deadline))
    finally:
        limiter.release(tok)


async def _in_pool(tok: RunToken, fn, *args, timeout_msg: str) -> Response:
    """Run ``fn(tok, *args, deadline)`` on the studio pool within RUN_TIMEOUT_S; map errors to HTTP."""
    deadline = time.monotonic() + RUN_TIMEOUT_S
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(_pool, fn, tok, *args, deadline)
    except Exception:
        limiter.release(tok)
        raise
    try:
        content = await asyncio.wait_for(fut, RUN_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):
        raise HTTPException(504, timeout_msg)
    except UnknownSymbol as e:
        raise HTTPException(404, str(e))
    except Busy as e:
        raise HTTPException(503, str(e))
    except SourceError as e:
        raise HTTPException(502, str(e))
    finally:
        limiter.release_user(tok)            # the user may run again; the thread frees the pool slot
    return Response(content=content, media_type="application/json")


def _symbol(raw: str) -> str:
    try:
        return norm_symbol(raw)
    except ValueError:
        raise HTTPException(422, f"Simbol '{raw}' tidak valid. Contoh: ETHUSDT.")


# ── routes ───────────────────────────────────────────────────────────────

@router.get("/catalog")
def get_catalog(_: Team) -> dict:
    return studio_catalog()


_TIMEOUT_MSG = "Uji melewati batas 15 detik. Kurangi jumlah bar atau syarat, lalu coba lagi."


@router.post("/run")
async def run(user: Team, body: Any = Body(...)) -> Response:
    req = _parse(RunRequest, body)
    symbol = _symbol(req.symbol)
    spec = _spec(req.strategy, req.timeframe)
    tok = limiter.acquire(_uid(user))
    return await _in_pool(tok, _do_run, symbol, req.timeframe, req.bars, spec, timeout_msg=_TIMEOUT_MSG)


_OVERLAYS_TIMEOUT_MSG = "Indikator melewati batas 15 detik. Kurangi jumlah bar atau indikator, lalu coba lagi."


@router.post("/overlays")
async def overlays(user: Team, body: Any = Body(...)) -> Response:
    """Candles + indicator drawings (lines, OB/FVG boxes, structure levels, lower panes) for the
    chosen blocks on one symbol: the Pasar chart's indicator menu. No strategy, no backtest;
    same auth, limits, pool and non-repainting block code as /run."""
    req = _parse(OverlaysRequest, body)
    symbol = _symbol(req.symbol)
    try:
        blocks = normalize_overlays(req.blocks, req.timeframe)
    except SpecError as e:
        raise HTTPException(422, str(e))
    tok = limiter.acquire(_uid(user))
    return await _in_pool(tok, _do_overlays, symbol, req.timeframe, req.bars, blocks,
                          timeout_msg=_OVERLAYS_TIMEOUT_MSG)


_uni_lock = threading.Lock()
_uni_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-universe")
UNIVERSE_TIMEOUT_S = 12.0


def _refresh_universe(deadline: float) -> dict:
    src = get_source()
    if not _uni_lock.acquire(blocking=False):          # a refresh is already running
        stale = src.cached_universe(float("inf"))
        if stale:
            return stale
        raise Busy("Daftar koin sedang dimuat. Coba lagi sebentar lagi.")
    try:
        return src.universe(deadline)
    finally:
        _uni_lock.release()


@router.get("/universe")
async def universe(_: Team, top: str = Query("100", max_length=6)) -> dict:
    """Served from the 1-hour cache; only a missing/expired cache triggers one refresh at a time
    (its own thread, deadline-bound, never the /run pool)."""
    try:
        n = int(top)
    except ValueError:
        raise HTTPException(422, "top harus bilangan bulat.")
    n = max(1, min(UNIVERSE_TOP_MAX, n))
    uni = get_source().cached_universe()
    if uni is None:
        loop = asyncio.get_running_loop()
        try:
            uni = await asyncio.wait_for(
                loop.run_in_executor(_uni_pool, _refresh_universe, time.monotonic() + UNIVERSE_TIMEOUT_S),
                UNIVERSE_TIMEOUT_S + 1)
        except (asyncio.TimeoutError, TimeoutError):
            raise HTTPException(504, "Daftar koin belum bisa diambil (terlalu lama). Coba lagi.")
        except Busy as e:
            raise HTTPException(503, str(e))
        except SourceError as e:
            raise HTTPException(502, str(e))
    return {"updated_at": uni["updated_at"], "symbols": uni["symbols"][:n]}


@router.post("/scans", status_code=202)
def create_scan(user: Team, conn: Conn, body: Any = Body(...)) -> dict:
    req = _parse(ScanRequest, body)
    spec = _spec(req.strategy, req.timeframe)
    try:
        scan_id, _job = store.create_scan(conn, _uid(user), req.timeframe, req.universe, req.bars, spec)
    except store.CapError as e:
        raise HTTPException(429, str(e))
    log.info("studio scan %s queued (%s %s %s bars)", scan_id, req.universe, req.timeframe, req.bars)
    return {"scan_id": scan_id, "status": "queued"}


def _own_scan(conn, scan_id: int, user: dict):
    row = store.get_row(conn, scan_id)
    if row is None or row["user_id"] != _uid(user):
        raise HTTPException(404, "Scan tidak ditemukan.")
    return row


@router.get("/scans")
def list_scans(user: Team, conn: Conn) -> list[dict]:
    return [store.public(r, with_results=False) for r in store.list_rows(conn, _uid(user))]


@router.get("/scans/{scan_id}")
def get_scan(scan_id: int, user: Team, conn: Conn) -> Response:
    # sync route: runs in the threadpool, and the bytes are built here, not on the event loop
    return Response(content=json_bytes(store.public(_own_scan(conn, scan_id, user))),
                    media_type="application/json")


@router.post("/scans/{scan_id}/cancel")
def cancel_scan(scan_id: int, user: Team, conn: Conn) -> dict:
    row = _own_scan(conn, scan_id, user)
    status = store.cancel(conn, int(row["id"]))
    return {"scan_id": int(row["id"]), "status": status}


__all__ = ["router", "limiter", "TIMEFRAMES"]
