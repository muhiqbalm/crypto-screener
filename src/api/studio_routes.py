"""/api/v1/studio: Studio strategi (quick strategy tester + multi-symbol scanner).

Analysis only: never imports src.trading beyond the shared Lab auth dependency,
never touches orders, keys, the webhook or TRADING_* settings.

* ``/run`` is synchronous but bounded: <= 3000 bars, 15 s, 1 concurrent run per
  user (2 in total, on a dedicated 2-thread pool so the webhook's threadpool is
  never used) and 20 runs per minute per user.
* Scans are queued as lab job ``studio_scan`` and run in the lab worker, never in
  this process.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.lab import db as labdb
from src.studio import store
from src.studio.blocks import TIMEFRAMES, Ctx
from src.studio.catalog import catalog as studio_catalog
from src.studio.engine import run_payload, warmup_bars
from src.studio.klines import Busy, SourceError, UnknownSymbol, get_source
from src.studio.spec import SpecError, normalize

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


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeframe: Timeframe
    universe: Literal["bmtm29", "top50", "top100", "top200"] = "top100"
    bars: int = Field(1000, ge=300, le=1500)
    strategy: dict


_FIELD = {"symbol": "Simbol", "timeframe": "Timeframe", "bars": "Jumlah bar", "strategy": "Strategi",
          "universe": "Universe"}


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

class RunLimiter:
    """Per-user rate (sliding minute) + per-user and total concurrency, in-process."""

    def __init__(self, per_min: int = RUN_PER_MIN, per_user: int = RUN_CONCURRENT_PER_USER,
                 total: int = RUN_CONCURRENT_TOTAL) -> None:
        self.per_min, self.per_user, self.total = per_min, per_user, total
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = defaultdict(deque)
        self._running: dict[str, int] = defaultdict(int)

    def acquire(self, uid: str) -> None:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[uid]
            while hits and now - hits[0] >= 60.0:
                hits.popleft()
            if self._running[uid] >= self.per_user:
                raise HTTPException(429, "Uji sebelumnya masih berjalan. Tunggu sampai selesai.")
            if sum(self._running.values()) >= self.total:
                raise HTTPException(429, "Server sedang menjalankan uji lain. Coba lagi beberapa detik lagi.")
            if len(hits) >= self.per_min:
                raise HTTPException(429, f"Maksimal {self.per_min} uji per menit. Tunggu sebentar.")
            hits.append(now)
            self._running[uid] += 1

    def release(self, uid: str) -> None:
        with self._lock:
            self._running[uid] = max(0, self._running[uid] - 1)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._running.clear()


limiter = RunLimiter()


def _do_run(uid: str, symbol: str, timeframe: str, bars: int, spec: dict, deadline: float) -> dict:
    try:
        src = get_source()
        try:
            known = {u["symbol"] for u in src.universe()["symbols"]}
        except Busy:
            raise
        except SourceError:
            known = None                      # no universe right now: let the kline call decide
        if known is not None and symbol not in known:
            raise UnknownSymbol(f"Simbol {symbol} tidak ditemukan di Binance USD-M (perp USDT yang aktif).")
        df = src.klines(symbol, timeframe, bars + min(500, warmup_bars(spec, timeframe)), deadline)
        if df is None or len(df) < MIN_RUN_BARS:
            raise SourceError(f"Data {symbol} {timeframe} terlalu sedikit ({0 if df is None else len(df)} bar).")
        return run_payload(Ctx.from_df(df, timeframe), spec, symbol, bars, deadline)
    finally:
        limiter.release(uid)


# ── routes ───────────────────────────────────────────────────────────────

@router.get("/catalog")
def get_catalog(_: Team) -> dict:
    return studio_catalog()


@router.post("/run")
async def run(user: Team, body: Any = Body(...)) -> dict:
    req = _parse(RunRequest, body)
    try:
        symbol = norm_symbol(req.symbol)
    except ValueError:
        raise HTTPException(422, f"Simbol '{req.symbol}' tidak valid. Contoh: ETHUSDT.")
    spec = _spec(req.strategy, req.timeframe)
    uid = _uid(user)
    limiter.acquire(uid)
    deadline = time.monotonic() + RUN_TIMEOUT_S
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(_pool, _do_run, uid, symbol, req.timeframe, req.bars, spec, deadline)
    except Exception:
        limiter.release(uid)
        raise
    try:
        return await asyncio.wait_for(fut, RUN_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise HTTPException(504, "Uji melewati batas 15 detik. Kurangi jumlah bar atau syarat, lalu coba lagi.")
    except UnknownSymbol as e:
        raise HTTPException(404, str(e))
    except Busy as e:
        raise HTTPException(503, str(e))
    except SourceError as e:
        raise HTTPException(502, str(e))
    except TimeoutError:
        raise HTTPException(504, "Uji melewati batas 15 detik. Kurangi jumlah bar atau syarat, lalu coba lagi.")


@router.get("/universe")
async def universe(_: Team, top: str = Query("100", max_length=6)) -> dict:
    try:
        n = int(top)
    except ValueError:
        raise HTTPException(422, "top harus bilangan bulat.")
    n = max(1, min(UNIVERSE_TOP_MAX, n))
    loop = asyncio.get_running_loop()
    try:
        uni = await asyncio.wait_for(loop.run_in_executor(_pool, lambda: get_source().universe()), RUN_TIMEOUT_S)
    except asyncio.TimeoutError:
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
def get_scan(scan_id: int, user: Team, conn: Conn) -> dict:
    return store.public(_own_scan(conn, scan_id, user))


@router.post("/scans/{scan_id}/cancel")
def cancel_scan(scan_id: int, user: Team, conn: Conn) -> dict:
    row = _own_scan(conn, scan_id, user)
    status = store.cancel(conn, int(row["id"]))
    return {"scan_id": int(row["id"]), "status": status}


__all__ = ["router", "limiter", "TIMEFRAMES"]
