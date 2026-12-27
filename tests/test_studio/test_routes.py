"""/api/v1/studio routes with the kline source mocked (never the network)."""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from src.api import studio_routes
from src.api.app import create_app
from src.trading.active_user_guard import active_user_guard
from src.trading.router import get_supabase_client

SPEC = {"direction": "both",
        "entry_long": [{"block": "ema_cross", "signal": "cross_up"}],
        "entry_short": [{"block": "ema_cross", "signal": "cross_down"}],
        "filters_long": [{"block": "ema_trend", "signal": "above", "params": {"length": 50}}],
        "filters_short": [{"block": "ema_trend", "signal": "below", "params": {"length": 50}}]}
RUN = {"symbol": "ETHUSDT", "timeframe": "4h", "bars": 500, "strategy": SPEC}
SCAN = {"timeframe": "4h", "universe": "top50", "bars": 400, "strategy": SPEC}


class _NoUsers:
    def table(self, *_):
        raise RuntimeError("no users table in tests")


@pytest.fixture
def client_for(lab_env, fake_source):
    studio_routes.limiter.reset()

    def make(sub):
        app = create_app()
        app.dependency_overrides[get_supabase_client] = lambda: _NoUsers()
        if sub is not None:
            app.dependency_overrides[active_user_guard] = lambda: {"sub": sub}
        return TestClient(app)
    yield make
    studio_routes.limiter.reset()


def test_auth_required(client_for):
    c = client_for(None)
    assert c.get("/api/v1/studio/catalog").status_code == 401
    assert c.post("/api/v1/studio/run", json=RUN).status_code == 401
    assert c.get("/api/v1/studio/scans").status_code == 401


def test_catalog_for_any_team_member(client_for):
    r = client_for("u-plain").get("/api/v1/studio/catalog")
    assert r.status_code == 200
    body = r.json()
    assert body["timeframes"] == ["15m", "1h", "4h", "1d"]
    assert len(body["presets"]) == 8 and body["blocks"][0]["id"] == "order_block"


def test_run_happy_path(client_for, fake_source):
    r = client_for("u1").post("/api/v1/studio/run", json=RUN)
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["symbol"] == "ETHUSDT" and b["timeframe"] == "4h"
    assert len(b["candles"]) == 500 and set(b["candles"][0]) == {"t", "o", "h", "l", "c", "v"}
    assert b["equity"][0]["v"] == 100.0 and b["stats"]["bars"] == 500
    assert set(b["overlays"]) == {"lines", "boxes", "markers"}
    assert {"EMA 9", "EMA 21", "EMA 50"} <= {ln["label"] for ln in b["overlays"]["lines"]}
    assert b["signal_now"] is None or b["signal_now"]["side"] in ("long", "short")
    assert isinstance(b["warnings"], list)
    sym, tf, bars = fake_source.calls[-1]
    assert (sym, tf) == ("ETHUSDT", "4h") and bars > 500          # + warm-up bars


def test_run_normalises_symbol_and_preset_runs(client_for):
    c = client_for("u1")
    preset = c.get("/api/v1/studio/catalog").json()["presets"][0]
    r = c.post("/api/v1/studio/run", json={"symbol": "eth/usdt", "timeframe": "1h", "strategy": preset["strategy"]})
    assert r.status_code == 200, r.text
    assert r.json()["symbol"] == "ETHUSDT" and len(r.json()["candles"]) == 1000


def test_run_unknown_symbol_404(client_for):
    r = client_for("u1").post("/api/v1/studio/run", json={**RUN, "symbol": "NOPEUSDT"})
    assert r.status_code == 404 and "tidak ditemukan" in r.json()["detail"]


@pytest.mark.parametrize("body,needle", [
    ({**RUN, "bars": 100}, "Jumlah bar minimal 200"),
    ({**RUN, "bars": 4000}, "Jumlah bar maksimal 3000"),
    ({**RUN, "timeframe": "5m"}, "Timeframe harus salah satu dari"),
    ({k: v for k, v in RUN.items() if k != "strategy"}, "Strategi wajib diisi"),
    ({**RUN, "extra": 1}, "tidak dikenal"),
    ({**RUN, "symbol": "???"}, "tidak valid"),
    ({**RUN, "strategy": {**SPEC, "entry_long": [{"block": "zzz", "signal": "a"}]}}, "blok 'zzz' tidak dikenal"),
    ({**RUN, "strategy": {**SPEC, "entry_long": [{"block": "ema_cross", "signal": "cross_up",
                                                   "params": {"fast": 1}}]}}, "harus di antara 2 dan 200"),
])
def test_run_422_messages_are_indonesian(client_for, body, needle):
    r = client_for("u1").post("/api/v1/studio/run", json=body)
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str) and needle in r.json()["detail"], r.json()


def test_run_rate_limit_per_user(client_for, monkeypatch):
    monkeypatch.setattr(studio_routes.limiter, "per_min", 3)
    c = client_for("u1")
    for _ in range(3):
        assert c.post("/api/v1/studio/run", json=RUN).status_code == 200
    r = c.post("/api/v1/studio/run", json=RUN)
    assert r.status_code == 429 and "per menit" in r.json()["detail"]
    assert client_for("u2").post("/api/v1/studio/run", json=RUN).status_code == 200


def test_run_one_concurrent_per_user_and_total_cap(client_for):
    lim = studio_routes.limiter
    lim.acquire("u1")
    try:
        r = client_for("u1").post("/api/v1/studio/run", json=RUN)
        assert r.status_code == 429 and "masih berjalan" in r.json()["detail"]
        lim.acquire("u2")
        r = client_for("u3").post("/api/v1/studio/run", json=RUN)
        assert r.status_code == 429 and "uji lain" in r.json()["detail"]
    finally:
        lim.reset()


def test_run_timeout_504_frees_the_user_slot_at_once(client_for, fake_source, monkeypatch):
    monkeypatch.setattr(studio_routes, "RUN_TIMEOUT_S", 0.2)
    fake_source.delay = 0.6
    c = client_for("u1")
    r = c.post("/api/v1/studio/run", json=RUN)
    assert r.status_code == 504 and "15 detik" in r.json()["detail"]
    assert studio_routes.limiter.running("u1") == 0          # not locked out while the thread finishes
    fake_source.delay = 0.0
    monkeypatch.setattr(studio_routes, "RUN_TIMEOUT_S", 15.0)
    r2 = c.post("/api/v1/studio/run", json=RUN)               # right after the 504
    assert r2.status_code == 200, r2.text
    time.sleep(0.8)
    assert studio_routes.limiter._busy == 0


def test_run_never_fetches_the_universe(client_for, fake_source):
    """Symbol check uses a fresh cached universe only; without one the kline fetch decides."""
    def boom(*a, **k):
        raise AssertionError("universe() must not be called by /run")
    fake_source.universe = boom
    fake_source.cached_universe = lambda max_age_s=None: None
    c = client_for("u1")
    assert c.post("/api/v1/studio/run", json=RUN).status_code == 200
    r = c.post("/api/v1/studio/run", json={**RUN, "symbol": "NOPEUSDT"})
    assert r.status_code == 404 and "tidak ada" in r.json()["detail"]   # -1121 from the kline call


def test_run_response_is_compact_json_bytes(client_for):
    r = client_for("u1").post("/api/v1/studio/run", json=RUN)
    assert r.headers["content-type"].startswith("application/json")
    assert b'": ' not in r.content[:2000] and r.json()["stats"]["bars"] == 500


def test_universe_served_from_cache_without_the_run_pool(client_for, fake_source):
    calls = []
    fake_source.universe = lambda deadline=None: calls.append(1)
    b = client_for("u1").get("/api/v1/studio/universe?top=3").json()
    assert len(b["symbols"]) == 3 and calls == []


def test_universe_refresh_when_cache_missing(client_for, fake_source):
    real = fake_source._uni
    fake_source.cached_universe = lambda max_age_s=None: None
    calls = []
    fake_source.universe = lambda deadline=None: (calls.append(deadline), real())[1]
    b = client_for("u1").get("/api/v1/studio/universe?top=2").json()
    assert [s["symbol"] for s in b["symbols"]] == ["BTCUSDT", "ETHUSDT"]
    assert len(calls) == 1 and calls[0] is not None             # refresh is deadline-bound


def test_universe_top_capped(client_for):
    c = client_for("u1")
    b = c.get("/api/v1/studio/universe?top=2").json()
    assert [s["symbol"] for s in b["symbols"]] == ["BTCUSDT", "ETHUSDT"] and b["updated_at"] > 0
    assert len(c.get("/api/v1/studio/universe?top=999").json()["symbols"]) == 6
    assert c.get("/api/v1/studio/universe?top=abc").status_code == 422


def test_scan_create_caps_get_list_cancel(client_for):
    a, b, d = client_for("ua"), client_for("ub"), client_for("ud")
    r = a.post("/api/v1/studio/scans", json=SCAN)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    sid = r.json()["scan_id"]
    r = a.post("/api/v1/studio/scans", json=SCAN)
    assert r.status_code == 429 and "masih berjalan" in r.json()["detail"]
    assert b.post("/api/v1/studio/scans", json=SCAN).status_code == 202
    r = d.post("/api/v1/studio/scans", json=SCAN)
    assert r.status_code == 429 and "2 scan" in r.json()["detail"]

    g = a.get(f"/api/v1/studio/scans/{sid}").json()
    assert g["status"] == "queued" and g["progress"] == {"done": 0, "total": 0, "eta_s": None}
    assert g["results"] == [] and g["errors"] == [] and g["timeframe"] == "4h" and g["universe"] == "top50"
    assert isinstance(g["created_at"], int) and g["finished_at"] is None
    assert b.get(f"/api/v1/studio/scans/{sid}").status_code == 404          # not the owner
    lst = a.get("/api/v1/studio/scans").json()
    assert [x["scan_id"] for x in lst] == [sid] and "results" not in lst[0]

    r = a.post(f"/api/v1/studio/scans/{sid}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert a.get(f"/api/v1/studio/scans/{sid}").json()["finished_at"] is not None
    assert d.post("/api/v1/studio/scans", json=SCAN).status_code == 202     # a slot was freed


@pytest.mark.parametrize("body,needle", [
    ({**SCAN, "bars": 200}, "Jumlah bar minimal 300"),
    ({**SCAN, "bars": 2000}, "Jumlah bar maksimal 1500"),
    ({**SCAN, "universe": "all"}, "Universe harus salah satu dari"),
    ({**SCAN, "strategy": {"entry_long": []}}, "belum diisi"),
])
def test_scan_422(client_for, body, needle):
    r = client_for("u1").post("/api/v1/studio/scans", json=body)
    assert r.status_code == 422 and needle in r.json()["detail"]


# ── /overlays (indicator drawings for the Pasar chart) ──────────────────

OVL = {"symbol": "ETHUSDT", "timeframe": "4h", "bars": 400,
       "blocks": [{"block": "ema_trend", "params": {"length": 50}}, {"block": "order_block", "params": {}},
                  {"block": "rsi"}, {"block": "market_structure"}]}


def test_overlays_auth_required(client_for):
    assert client_for(None).post("/api/v1/studio/overlays", json=OVL).status_code == 401


def test_overlays_happy_path_for_any_team_member(client_for, fake_source):
    r = client_for("u-plain").post("/api/v1/studio/overlays", json=OVL)
    assert r.status_code == 200, r.text
    b = r.json()
    assert set(b) == {"symbol", "timeframe", "candles", "overlays"}          # no trades / stats / equity
    assert b["symbol"] == "ETHUSDT" and b["timeframe"] == "4h" and len(b["candles"]) == 400
    assert set(b["overlays"]) == {"lines", "boxes", "markers"} and b["overlays"]["markers"] == []
    lines = b["overlays"]["lines"]
    assert "EMA 50" in {ln["label"] for ln in lines}
    rsi = [ln for ln in lines if ln["pane"] == "lower"]
    assert rsi and all(ln.get("group") for ln in rsi)
    first_t = b["candles"][0]["t"]
    assert all(p["t"] >= first_t for ln in lines for p in ln["points"])
    assert all(bx["t1"] >= first_t for bx in b["overlays"]["boxes"])
    sym, tf, bars = fake_source.calls[-1]
    assert (sym, tf) == ("ETHUSDT", "4h") and bars > 400                       # + warm-up bars
    assert b'": ' not in r.content[:2000]                                      # compact JSON bytes


def test_overlays_match_run_overlays_for_the_same_blocks(client_for):
    """Same block code as /run: an EMA line is identical whether drawn alone or inside a strategy."""
    c = client_for("u1")
    run = c.post("/api/v1/studio/run", json=RUN).json()
    ovl = c.post("/api/v1/studio/overlays", json={"symbol": "ETHUSDT", "timeframe": "4h", "bars": 500,
                                                  "blocks": [{"block": "ema_trend", "params": {"length": 50}}]})
    assert ovl.status_code == 200, ovl.text
    pick = lambda body: next(ln for ln in body["overlays"]["lines"] if ln["label"] == "EMA 50")  # noqa: E731
    assert pick(ovl.json())["points"] == pick(run)["points"]
    assert ovl.json()["candles"] == run["candles"]


def test_overlays_empty_and_duplicate_blocks(client_for):
    c = client_for("u1")
    r = c.post("/api/v1/studio/overlays", json={**OVL, "blocks": []})
    assert r.status_code == 200 and r.json()["overlays"]["lines"] == [] and len(r.json()["candles"]) == 400
    r = c.post("/api/v1/studio/overlays", json={**OVL, "blocks": [{"block": "ema_trend"}, {"block": "ema_trend",
                                                                    "params": {"length": 200}}]})
    assert [ln["label"] for ln in r.json()["overlays"]["lines"]] == ["EMA 200"]   # same params = once


def test_overlays_unknown_symbol_404(client_for):
    r = client_for("u1").post("/api/v1/studio/overlays", json={**OVL, "symbol": "NOPEUSDT"})
    assert r.status_code == 404 and "tidak ditemukan" in r.json()["detail"]


@pytest.mark.parametrize("body,needle", [
    ({**OVL, "bars": 100}, "Jumlah bar minimal 200"),
    ({**OVL, "bars": 4000}, "Jumlah bar maksimal 3000"),
    ({**OVL, "timeframe": "1w"}, "Timeframe harus salah satu dari"),
    ({k: v for k, v in OVL.items() if k != "blocks"}, "Indikator wajib diisi"),
    ({**OVL, "blocks": {"block": "rsi"}}, "Indikator harus berupa daftar"),
    ({**OVL, "strategy": {}}, "tidak dikenal"),
    ({**OVL, "symbol": "???"}, "tidak valid"),
    ({**OVL, "blocks": [{"block": "zzz"}]}, "blok 'zzz' tidak dikenal"),
    ({**OVL, "blocks": [{"block": "volume_spike"}]}, "tidak punya gambar di chart"),
    ({**OVL, "blocks": [{"block": "rsi", "signal": "x"}]}, "kolom tidak dikenal: signal"),
    ({**OVL, "blocks": [{"block": "ema_trend", "params": {"length": 1}}]}, "harus di antara"),
    ({**OVL, "blocks": [{"block": "ema_trend", "params": {"len": 9}}]}, "parameter tidak dikenal"),
    ({**OVL, "blocks": [{"block": "macd", "params": {"fast": 30, "slow": 20}}]}, "EMA cepat harus lebih kecil"),
    ({**OVL, "blocks": [{"block": "htf_ema", "params": {"htf": "4h"}}]}, "harus lebih besar dari timeframe chart"),
    ({**OVL, "blocks": [{"block": "ema_trend", "params": {"length": n}} for n in range(10, 19)]}, "Maksimal 8"),
])
def test_overlays_422_messages_are_indonesian(client_for, body, needle):
    r = client_for("u1").post("/api/v1/studio/overlays", json=body)
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str) and needle in r.json()["detail"], r.json()


def test_overlays_share_the_run_limits(client_for, monkeypatch):
    lim = studio_routes.limiter
    lim.acquire("u1")
    try:
        r = client_for("u1").post("/api/v1/studio/overlays", json=OVL)
        assert r.status_code == 429 and "masih berjalan" in r.json()["detail"]
    finally:
        lim.reset()
    monkeypatch.setattr(studio_routes.limiter, "per_min", 2)
    c = client_for("u2")
    assert c.post("/api/v1/studio/run", json=RUN).status_code == 200
    assert c.post("/api/v1/studio/overlays", json=OVL).status_code == 200
    r = c.post("/api/v1/studio/overlays", json=OVL)
    assert r.status_code == 429 and "per menit" in r.json()["detail"]


def test_overlays_timeout_504(client_for, fake_source, monkeypatch):
    monkeypatch.setattr(studio_routes, "RUN_TIMEOUT_S", 0.2)
    fake_source.delay = 0.6
    r = client_for("u1").post("/api/v1/studio/overlays", json=OVL)
    assert r.status_code == 504 and "Indikator melewati batas" in r.json()["detail"]
    assert studio_routes.limiter.running("u1") == 0
    time.sleep(0.8)
    monkeypatch.setattr(studio_routes, "RUN_TIMEOUT_S", 15.0)
    fake_source.delay = 0.0


def test_overlays_htf_block_fetches_the_higher_timeframe(client_for, fake_source):
    r = client_for("u1").post("/api/v1/studio/overlays", json={
        "symbol": "BTCUSDT", "timeframe": "1h", "bars": 300, "blocks": [{"block": "htf_ema", "params": {"htf": "1d"}}]})
    assert r.status_code == 200, r.text
    assert {c[1] for c in fake_source.calls} == {"1h", "1d"}
