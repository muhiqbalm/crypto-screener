"""studio_scan end to end (fake kline source), worker lanes, and the src.trading import ban."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from src.lab import db as labdb
from src.lab import queue as q
from src.lab import runner
from src.lab.settings import get_lab_settings
from src.lab.worker import FAST_KINDS, PRIORITY_KINDS, SCREENER_VENV_KINDS, Worker
from src.studio import klines, scan, store
from src.studio.spec import normalize

from .conftest import FakeSource

SPEC = normalize({"entry_long": [{"block": "ema_cross", "signal": "fast_above"}],
                  "entry_short": [{"block": "ema_cross", "signal": "fast_below"}]}, "4h")
REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def conn(lab_env):
    c = labdb.connect()
    store.ensure_schema(c)
    yield c
    c.close()


def _claim(conn, job_id):
    job = q.claim(conn, "test-worker")
    assert job is not None and job["id"] == job_id and job["kind"] == "studio_scan"
    return job


def test_scan_end_to_end_through_runner(conn, fake_source):
    sid, job_id = store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)
    _claim(conn, job_id)
    assert runner.main([str(job_id)]) == 0
    assert q.get_job(conn, job_id)["status"] == "done"
    row = store.get_row(conn, sid)
    out = store.public(row)
    assert out["status"] == "done" and out["finished_at"] is not None
    assert out["progress"] == {"done": 6, "total": 6, "eta_s": None}
    assert {r["symbol"] for r in out["results"]} == {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"}
    assert out["errors"] == [{"symbol": "NEWUSDT", "message": "Data kurang dari 300 bar"}]
    r0 = out["results"][0]
    assert set(r0) == {"symbol", "quote_volume_24h", "last_price", "signal_now", "bars_since_last_signal", "stats"}
    assert set(r0["stats"]) == {"trades", "win_rate", "profit_factor", "total_return_pct", "max_drawdown_pct"}
    # fast_above/below is a state: some side is true on the last bar of every symbol
    assert all(r["signal_now"] and r["bars_since_last_signal"] == 0 for r in out["results"])
    assert max(b for _, _, b in fake_source.calls) <= scan.FETCH_CAP


def test_results_sorted_signal_first(conn):
    rows = [{"symbol": "A", "signal_now": None, "bars_since_last_signal": 3, "quote_volume_24h": 9.0},
            {"symbol": "B", "signal_now": {"side": "long"}, "bars_since_last_signal": 0, "quote_volume_24h": 1.0},
            {"symbol": "C", "signal_now": None, "bars_since_last_signal": None, "quote_volume_24h": 5.0},
            {"symbol": "D", "signal_now": None, "bars_since_last_signal": 1, "quote_volume_24h": 2.0}]
    assert [r["symbol"] for r in sorted(rows, key=store._sort_key)] == ["B", "D", "A", "C"]


def test_partial_results_visible_and_cancel_stops_the_scan(conn):
    sid, job_id = store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)
    job = _claim(conn, job_id)
    seen = []

    def on_klines(symbol):
        seen.append(symbol)
        if len(seen) == 3:              # while the 3rd symbol runs: the partial rows are polled, then cancelled
            with labdb.session() as c2:
                mid = store.public(store.get_row(c2, sid))
                assert mid["status"] == "running" and mid["progress"]["done"] == 2 and len(mid["results"]) == 2
                assert store.cancel(c2, sid) == "cancelled"

    src = FakeSource(on_klines=on_klines)
    res = scan.execute(conn, job, src=src)
    assert res == {"cancelled": True, "done": 3}
    out = store.public(store.get_row(conn, sid))
    assert out["status"] == "cancelled" and len(out["results"]) == 2       # the 3rd write was refused
    assert seen == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert q.get_job(conn, job_id)["cancel_requested"] == 1


def test_bmtm29_universe_uses_screener_coins(conn):
    src = FakeSource(symbols=["ETHUSDT", "BTCUSDT", "PEPEUSDT"])
    uni = scan.resolve_universe("bmtm29", src)
    assert [u["symbol"] for u in uni] == ["ETHUSDT", "BTCUSDT"]          # by volume, only BMTM coins


def test_dead_job_marks_scan_error(conn):
    sid, job_id = store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)
    _claim(conn, job_id)
    store.mark_running(conn, sid, 50)
    q.finish(conn, job_id, "error", "timeout after 1800s (batas waktu job; atur LAB_JOB_TIMEOUTS)")
    out = store.public(store.get_row(conn, sid))
    assert out["status"] == "error" and "batas waktu" in out["error"]
    assert store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)[0] > sid   # cap freed


def test_universe_failure_ends_scan_with_message(conn):
    class Down(FakeSource):
        def universe(self, deadline=None):
            raise klines.SourceError("Daftar koin Binance belum bisa diambil. Coba lagi sebentar lagi.")

    sid, job_id = store.create_scan(conn, "u1", "4h", "top100", 400, SPEC)
    scan.execute(conn, _claim(conn, job_id), src=Down())
    out = store.public(store.get_row(conn, sid))
    assert out["status"] == "error" and "belum bisa diambil" in out["error"]


def test_schema_is_additive_and_idempotent(lab_env):
    c = labdb.connect()
    store.ensure_schema(c)
    store.ensure_schema(c)
    cols = {r[1] for r in c.execute("PRAGMA table_info(studio_scans)")}
    assert {"user_id", "status", "results_json", "errors_json", "job_id", "progress_done"} <= cols
    assert c.execute("SELECT COUNT(*) FROM lab_jobs").fetchone()[0] == 0     # lab tables untouched
    c.close()


def test_studio_scan_runs_in_normal_lane_under_screener_venv(lab_env):
    assert "studio_scan" not in FAST_KINDS and "studio_scan" not in PRIORITY_KINDS
    assert "studio_scan" in SCREENER_VENV_KINDS
    s = get_lab_settings()
    assert s.timeout_for("studio_scan") == 1800
    w = Worker(settings=s)
    assert w._cmd(5, "studio_scan")[0] == sys.executable


def test_priority_jobs_are_not_starved_by_a_scan(conn, lab_env):
    """A queued studio_scan never blocks the priority lane (watch_eval after a candle close)."""
    store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)
    watch = q.enqueue(conn, "watch_eval", 1, {})
    conn.commit()
    w = Worker(settings=get_lab_settings(), command=[sys.executable, "-c", "import time; time.sleep(3)"])
    w.tick(conn)
    kinds = sorted(r.job["kind"] for r in w.running.values())
    assert kinds == ["studio_scan", "watch_eval"]
    assert any(r.job["id"] == watch for r in w.running.values())
    for r in list(w.running.values()):
        w._kill(r, "test done")


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                parts = ["src", "studio"][: max(0, 2 - (node.level - 1))]
                mod = ".".join(parts + ([mod] if mod else []))
            out.append(mod)
    return out


def test_studio_never_imports_trading_statically():
    files = sorted((REPO / "src" / "studio").glob("*.py"))
    assert files
    for f in files:
        bad = [m for m in _imports(f) if m == "src.trading" or m.startswith("src.trading.")
               or m == "trading" or m.startswith("trading.")]
        assert not bad, f"{f.name} imports {bad}"


def test_studio_never_imports_trading_at_runtime():
    code = ("import sys; import src.studio.scan, src.studio.engine, src.studio.catalog, src.studio.klines; "
            "src.studio.klines.bmtm29(); "
            "bad=[m for m in sys.modules if m.startswith('src.trading')]; print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_scan_fetches_one_page_per_symbol_and_top200_is_cheaper(conn):
    for universe, cap in (("top50", 1499), ("top200", 999)):
        src = FakeSource()
        sid, job_id = store.create_scan(conn, "u-" + universe, "4h", universe, 1500, SPEC)
        scan.execute(conn, _claim(conn, job_id), src=src)
        assert max(n for _, _, n in src.calls) <= cap
        assert store.public(store.get_row(conn, sid))["status"] == "done"
    assert klines.get_lane() == "interactive"                  # restored after the job


def test_scan_progress_has_an_eta(conn):
    sid, job_id = store.create_scan(conn, "u1", "4h", "top50", 400, SPEC)
    _claim(conn, job_id)
    store.mark_running(conn, sid, 50)
    conn.execute("UPDATE studio_scans SET started_at=? WHERE id=?", ("2020-01-01T00:00:00.000000Z", sid))
    store.write_progress(conn, sid, 10, [], [])
    row = conn.execute("SELECT * FROM studio_scans WHERE id=?", (sid,)).fetchone()
    prog = store.public(row)["progress"]
    assert prog["done"] == 10 and prog["total"] == 50 and prog["eta_s"] > 0
    import time as _t
    started = _t.time() - 100
    conn.execute("UPDATE studio_scans SET started_at=? WHERE id=?",
                 (_t.strftime("%Y-%m-%dT%H:%M:%S.000000Z", _t.gmtime(started)), sid))
    row = conn.execute("SELECT * FROM studio_scans WHERE id=?", (sid,)).fetchone()
    assert store.public(row)["progress"]["eta_s"] == pytest.approx(400, abs=5)
