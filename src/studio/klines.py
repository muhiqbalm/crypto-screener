"""Public Binance USD-M kline + universe source for the Studio.

* ccxt ``binanceusdm`` public endpoints only (no keys), raw implicit calls so no
  market loading is needed (klines weight 1/2/5/10 by limit, exchangeInfo 1,
  24h tickers 40).
* Request weight is throttled to <= 300 per minute ACROSS processes (API + lab
  worker children) with a small flock-guarded ledger file, the same budget as
  ``src/lab/data_cache.py``.
* Interactive callers (/run) get the full budget; background callers (scan jobs,
  ``set_lane("background")``) may only fill it up to 200, so a scan can never
  starve the chart.
* Closed bars only: a bar counts as closed 10 s after its close time; the
  still-forming last bar is dropped. A page fetched within 30 s of a bar close is
  not cached (Binance may still amend the just-closed bar).
* Klines are cached per symbol/timeframe on disk until the next bar close. For the
  29 BMTM coins the Lab's parquet cache is reused when fresh (pyarrow needed; the
  missing tail is fetched and merged in memory, the Lab files are never written).
* The universe (TRADING USDT perps by 24h quote volume) is cached for 1 hour.

Tests replace the source with ``set_source(fake)``.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Optional, Protocol

import numpy as np
import pandas as pd

from src.lab.settings import get_lab_settings

from .blocks import TF_SECONDS

log = logging.getLogger("studio.klines")

WEIGHT_PER_MIN = int(os.environ.get("LAB_STUDIO_WEIGHT_PER_MIN", "300"))
BACKGROUND_WEIGHT_PER_MIN = int(os.environ.get("LAB_STUDIO_BG_WEIGHT_PER_MIN", "200"))
UNIVERSE_TTL_S = 3600
PAGE = 1500                  # one request, INCLUDING the forming bar (limit 1500 = weight 10)
CLOSE_GRACE_S = 10           # a bar is closed only 10 s after its close time
NO_CACHE_AFTER_CLOSE_S = 30  # don't cache a page fetched this soon after a bar close
WEEK_OFFSET_S = 4 * 86400    # Binance weeks start Monday 00:00 UTC (epoch was a Thursday)
COLUMNS = ["t", "o", "h", "l", "c", "v"]

BMTM29_DEFAULT = (
    "BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT,DOGEUSDT,ADAUSDT,AVAXUSDT,LINKUSDT,SUIUSDT,NEARUSDT,APTUSDT,"
    "1000PEPEUSDT,1000SHIBUSDT,WIFUSDT,FETUSDT,RENDERUSDT,ARBUSDT,OPUSDT,TIAUSDT,INJUSDT,DOTUSDT,LTCUSDT,"
    "UNIUSDT,AAVEUSDT,GALAUSDT,SEIUSDT,HYPEUSDT,ZECUSDT"
).split(",")


class SourceError(RuntimeError):
    """Data could not be fetched; the message is user-facing Indonesian."""


class UnknownSymbol(SourceError):
    pass


class Busy(SourceError):
    """The weight budget would be exceeded before the caller's deadline."""


class KlineSource(Protocol):
    def universe(self, deadline: Optional[float] = None) -> dict: ...
    def cached_universe(self, max_age_s: Optional[float] = None) -> Optional[dict]: ...
    def klines(self, symbol: str, timeframe: str, bars: int, deadline: Optional[float] = None) -> pd.DataFrame: ...


def bmtm29() -> list[str]:
    """The screener's 29 coins (src/config/settings.py symbols; built-in copy as fallback)."""
    return list(_bmtm29())


@lru_cache(maxsize=1)
def _bmtm29() -> tuple[str, ...]:
    try:
        from src.config.settings import Settings
        out = []
        for s in Settings().symbols_list:
            sym = s.split(":")[0].replace("/", "").upper()
            if sym not in out:
                out.append(sym)
        if out:
            return tuple(out)
    except Exception:  # noqa: BLE001
        pass
    return tuple(BMTM29_DEFAULT)


def studio_dir() -> Path:
    p = Path(get_lab_settings().data_dir).parent / "studio"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ── weight throttle (cross-process) ─────────────────────────────────────

_tlock = threading.Lock()
_lane = "interactive"


def set_lane(lane: str) -> None:
    """``background`` (scan jobs) caps this process at BACKGROUND_WEIGHT_PER_MIN of the shared budget."""
    global _lane
    assert lane in ("interactive", "background")
    _lane = lane


def get_lane() -> str:
    return _lane


def kline_weight(limit: int) -> int:
    if limit < 100:
        return 1
    if limit < 500:
        return 2
    if limit <= 1000:
        return 5
    return 10


def acquire_weight(weight: int, deadline: Optional[float] = None, budget: Optional[int] = None,
                   path: Optional[Path] = None) -> None:
    """Block until ``weight`` fits in the rolling 60 s budget; Busy if not before ``deadline``
    (time.monotonic). The ledger lives in a json file under an exclusive flock and counts every
    caller; background callers only get BACKGROUND_WEIGHT_PER_MIN of it."""
    if budget is None:
        budget = BACKGROUND_WEIGHT_PER_MIN if _lane == "background" else WEIGHT_PER_MIN
    weight = min(weight, budget)
    path = path or (studio_dir() / "_weight.json")
    while True:
        wait = 0.0
        with _tlock:
            fh = open(path.with_suffix(".lock"), "a")
            try:
                try:
                    import fcntl
                    fcntl.flock(fh, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                now = time.time()
                try:
                    led = [e for e in json.loads(path.read_text()) if now - e[0] < 60.0]
                except (OSError, ValueError, TypeError):
                    led = []
                used = sum(e[1] for e in led)
                if used + weight <= budget:
                    led.append([now, weight])
                    _atomic_write(path, json.dumps(led).encode())
                    return
                acc, wait = used, 1.0
                for ts, w in sorted(led):
                    acc -= w
                    if acc + weight <= budget:
                        wait = max(0.05, 60.0 - (now - ts))
                        break
            finally:
                fh.close()
        if deadline is not None and time.monotonic() + wait > deadline:
            raise Busy("Server sedang ramai mengambil data Binance. Coba lagi sebentar lagi.")
        time.sleep(min(wait, 5.0))


def _atomic_write(path: Path, data: bytes) -> None:
    """Unique temp file in the same directory, then rename: concurrent writers never interleave."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── frame helpers ────────────────────────────────────────────────────────

def _frame(rows: list) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    a = np.asarray([[float(x) for x in r[:6]] for r in rows], dtype=float)
    df = pd.DataFrame({"t": (a[:, 0] // 1000).astype(np.int64), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3],
                       "c": a[:, 4], "v": a[:, 5]})
    return df.drop_duplicates("t", keep="last").sort_values("t").reset_index(drop=True)


def drop_forming(df: pd.DataFrame, timeframe: str, now: Optional[float] = None) -> pd.DataFrame:
    now = time.time() if now is None else now
    return df[df["t"] + TF_SECONDS[timeframe] + CLOSE_GRACE_S <= now].reset_index(drop=True)


def last_closed_open(timeframe: str, now: Optional[float] = None) -> int:
    """Open time of the most recent CLOSED bar (close time + grace already passed)."""
    s = TF_SECONDS[timeframe]
    off = WEEK_OFFSET_S if timeframe == "1w" else 0
    now = (time.time() if now is None else now) - CLOSE_GRACE_S
    return int((now - off) // s) * s + off - s


def _fresh_close(timeframe: str, now: Optional[float] = None) -> bool:
    """True right after a bar close: the just-closed bar may still be amended, don't cache it."""
    now = time.time() if now is None else now
    close = last_closed_open(timeframe, now) + TF_SECONDS[timeframe]
    return now - close < NO_CACHE_AFTER_CLOSE_S


# ── the real source ──────────────────────────────────────────────────────

class BinanceSource:
    """Public binanceusdm via ccxt raw endpoints, with disk caches."""

    def __init__(self) -> None:
        self._ex = None
        self._lock = threading.Lock()

    def _exchange(self):
        with self._lock:
            if self._ex is None:
                import ccxt  # type: ignore
                self._ex = ccxt.binanceusdm({"enableRateLimit": True, "timeout": 10000})  # public only
            return self._ex

    # universe
    def cached_universe(self, max_age_s: Optional[float] = None) -> Optional[dict]:
        """The cached universe if it is younger than ``max_age_s`` (default 1 h); never fetches."""
        max_age_s = UNIVERSE_TTL_S if max_age_s is None else max_age_s
        try:
            cached = json.loads((studio_dir() / "universe.json").read_text())
            if time.time() - cached["updated_at"] < max_age_s:
                return cached
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def universe(self, deadline: Optional[float] = None) -> dict:
        fresh = self.cached_universe()
        if fresh is not None:
            return fresh
        stale = self.cached_universe(max_age_s=float("inf"))
        try:
            ex = self._exchange()
            acquire_weight(1, deadline)
            info = ex.fapiPublicGetExchangeInfo()
            acquire_weight(40, deadline)
            tick = ex.fapiPublicGetTicker24hr()
        except Exception as e:  # noqa: BLE001
            log.warning("studio universe fetch failed: %s", e)
            if stale:
                return stale
            if isinstance(e, SourceError):
                raise
            raise SourceError("Daftar koin Binance belum bisa diambil. Coba lagi sebentar lagi.") from e
        ok = {s["symbol"] for s in info.get("symbols", [])
              if s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"
              and s.get("contractType") == "PERPETUAL"}
        vol = {t["symbol"]: float(t.get("quoteVolume") or 0.0) for t in tick if t.get("symbol") in ok}
        b29 = set(bmtm29())
        syms = sorted(ok, key=lambda s: -vol.get(s, 0.0))
        out = {"updated_at": int(time.time()),
               "symbols": [{"symbol": s, "quote_volume_24h": vol.get(s, 0.0), "in_bmtm29": s in b29} for s in syms]}
        _atomic_write(studio_dir() / "universe.json", json.dumps(out).encode())
        return out

    # klines
    def _fetch(self, symbol: str, timeframe: str, limit: int, end_ms: Optional[int],
               deadline: Optional[float]) -> list:
        acquire_weight(kline_weight(limit), deadline)
        params = {"symbol": symbol, "interval": timeframe, "limit": int(limit)}
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        try:
            return self._exchange().fapiPublicGetKlines(params)
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            if "-1121" in msg or "Invalid symbol" in msg:
                raise UnknownSymbol(f"Simbol {symbol} tidak ada di Binance USD-M.") from e
            log.warning("studio klines %s %s failed: %s", symbol, timeframe, e)
            raise SourceError(f"Gagal mengambil candle {symbol} dari Binance. Coba lagi sebentar lagi.") from e

    def _fetch_recent(self, symbol: str, timeframe: str, bars: int, deadline: Optional[float]) -> pd.DataFrame:
        """The last ``bars`` closed bars, paged backwards (newest page first). The first page counts
        the forming bar, so up to 1499 closed bars cost exactly one request."""
        need = bars + 1
        rows: list = []
        end_ms = None
        while need > 0:
            lim = min(PAGE, need)
            page = self._fetch(symbol, timeframe, lim, end_ms, deadline)
            if not page:
                break
            rows = list(page) + rows
            need -= len(page)
            if len(page) < lim:
                break
            end_ms = int(page[0][0]) - 1
        return drop_forming(_frame(rows), timeframe).tail(bars).reset_index(drop=True)

    def _fetch_since(self, symbol: str, timeframe: str, since_t: int, deadline: Optional[float]) -> pd.DataFrame:
        missing = (last_closed_open(timeframe) - since_t) // TF_SECONDS[timeframe] + 1
        if missing <= 0:
            return pd.DataFrame(columns=COLUMNS)
        return self._fetch_recent(symbol, timeframe, int(missing), deadline)

    def _from_lab_cache(self, symbol: str, timeframe: str, bars: int, deadline: Optional[float]):
        if timeframe not in ("15m", "1h", "4h", "1d"):
            return None
        try:
            from src.lab import data_cache as dc
            if not dc.ohlcv_path(symbol, timeframe).exists():
                return None
            raw = dc.load_ohlcv(symbol, timeframe)       # needs pyarrow
        except Exception:  # noqa: BLE001 - no pyarrow / unreadable file -> plain fetch
            return None
        if raw is None or len(raw) < bars // 2:
            return None
        df = pd.DataFrame({"t": (raw["timestamp"].astype("int64") // 10**9).to_numpy(dtype=np.int64),
                           "o": raw["open"].to_numpy(float), "h": raw["high"].to_numpy(float),
                           "l": raw["low"].to_numpy(float), "c": raw["close"].to_numpy(float),
                           "v": raw["volume"].to_numpy(float)}).tail(bars + 50)
        last = int(df["t"].iloc[-1])
        lag = (last_closed_open(timeframe) - last) // TF_SECONDS[timeframe]
        if lag > 300:                                     # too stale: a plain fetch is cheaper
            return None
        if lag > 0:
            tail = self._fetch_since(symbol, timeframe, last + TF_SECONDS[timeframe], deadline)
            df = pd.concat([df, tail], ignore_index=True)
        df = df.drop_duplicates("t", keep="last").sort_values("t")
        return drop_forming(df, timeframe).tail(bars).reset_index(drop=True)

    def _cache_path(self, symbol: str, timeframe: str) -> Path:
        d = studio_dir() / "klines"
        d.mkdir(exist_ok=True)
        return d / f"{symbol}_{timeframe}.npz"

    def _read_cache(self, symbol: str, timeframe: str, bars: int) -> Optional[pd.DataFrame]:
        p = self._cache_path(symbol, timeframe)
        if not p.exists():
            return None
        try:
            with np.load(p) as z:
                a = np.asarray(z["a"], dtype=float)
            if a.ndim != 2 or a.shape[1] != len(COLUMNS):
                raise ValueError("bad shape")
        except Exception as e:  # noqa: BLE001 - corrupt/partial file: drop it and refetch
            log.warning("studio kline cache %s unreadable (%s); refetching", p.name, e)
            try:
                p.unlink()
            except OSError:
                pass
            return None
        if len(a) < bars or int(a[-1, 0]) != last_closed_open(timeframe):
            return None                                   # short, or a newer bar has closed since
        df = pd.DataFrame(a[-bars:, 1:], columns=COLUMNS[1:])
        df.insert(0, "t", a[-bars:, 0].astype(np.int64))
        return df

    def _write_cache(self, symbol: str, timeframe: str, df: pd.DataFrame) -> None:
        if not len(df) or _fresh_close(timeframe):
            return
        import io
        buf = io.BytesIO()
        np.savez(buf, a=df[COLUMNS].to_numpy(dtype=float))
        try:
            _atomic_write(self._cache_path(symbol, timeframe), buf.getvalue())
        except OSError as e:
            log.warning("studio kline cache write failed: %s", e)

    def klines(self, symbol: str, timeframe: str, bars: int, deadline: Optional[float] = None) -> pd.DataFrame:
        if timeframe not in TF_SECONDS:
            raise SourceError(f"Timeframe {timeframe} tidak didukung.")
        hit = self._read_cache(symbol, timeframe, bars)
        if hit is not None:
            return hit
        df = None
        if symbol in set(bmtm29()):
            df = self._from_lab_cache(symbol, timeframe, bars, deadline)
        if df is None or len(df) < bars:
            df = self._fetch_recent(symbol, timeframe, bars, deadline)
        self._write_cache(symbol, timeframe, df)
        return df


_source: Optional[KlineSource] = None
_slock = threading.Lock()


def get_source() -> KlineSource:
    global _source
    with _slock:
        if _source is None:
            _source = BinanceSource()
        return _source


def set_source(src: Optional[KlineSource]) -> None:
    """Swap the source (tests); None restores the real one on next use."""
    global _source
    with _slock:
        _source = src
