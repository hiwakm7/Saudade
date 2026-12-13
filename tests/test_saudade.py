"""Tester för terminalen Saudade: nivåstatus, nya endpoints och den fristående exporten (helt offline)."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from agents import AGENTS
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage
from main import PIPELINE
from terminal import saudade


@pytest.fixture(scope="module")
def demo_ctx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("saudade")
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp / "reports")
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    return ctx


@pytest.fixture(scope="module")
def api(demo_ctx):
    from terminal.server import Api
    return Api(demo_ctx)


def _bars(rows, start="2026-01-05 14:30"):
    idx = pd.date_range(start, periods=len(rows), freq="5min", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def _lv(price, side, active_from):
    return SimpleNamespace(price=price, side=side, active_from=active_from)


# ------------------------------------------------------------ nivåstatus enligt strategireglerna
def test_classify_sweep_break_untested():
    b = _bars([[99, 99.5, 98, 99], [99, 101, 98.5, 99.2], [99, 99.5, 98, 99]])
    assert saudade.classify(_lv(100, "high", b.index[0]), b)[0] == "svept"       # veke över, kropp innanför
    b2 = _bars([[99, 99.5, 98, 99], [99, 101, 98.5, 100.5]])
    assert saudade.classify(_lv(100, "high", b2.index[0]), b2)[0] == "bruten"    # stängning bortom = brott
    assert saudade.classify(_lv(102, "high", b.index[0]), b)[0] == "otestad"
    lo = _bars([[100, 101, 98.9, 100.5], [100, 101, 99.5, 100]])
    st, ts = saudade.classify(_lv(99, "low", lo.index[0]), lo)
    assert st == "svept" and ts == lo.index[0]


def test_classify_ignores_bars_before_activation_and_limit():
    b = _bars([[99, 101, 98, 99], [99, 99.5, 98, 99], [99, 99.5, 98, 99], [99, 101, 98, 99]])
    st, ts = saudade.classify(_lv(100, "high", b.index[1]), b)       # svepet före aktivering räknas inte
    assert st == "svept" and ts == b.index[3]
    assert saudade.classify(_lv(100, "high", b.index[1]), b, limit=2)[0] == "otestad"


def test_classify_stops_at_expiry():
    b = _bars([[99, 99.5, 98, 99], [99, 99.5, 98, 99], [99, 101, 98, 99]])
    lv = SimpleNamespace(price=100, side="high", active_from=b.index[0], expires=b.index[2])
    assert saudade.classify(lv, b)[0] == "otestad"              # svepet kom efter att nivån gått ut
    lv.expires = b.index[2] + pd.Timedelta(minutes=5)
    assert saudade.classify(lv, b)[0] == "svept"


def test_chart_levels_only_valid_levels(demo_ctx):
    from strategy.liquidity import intraday_levels
    cfg, store = demo_ctx.config, demo_ctx.store
    b5 = store.get_bars("NQ=F", "5m")
    s1 = cfg.get_path("strategies.s1_intraday")
    valid = {(round(l.price, 6), l.side) for l in intraday_levels(b5, s1, store.get_events(s1["news_events"]))
             if l.active_from <= b5.index[-1] < l.expires}
    shown = saudade.chart_levels(store, cfg, "NQ=F", "5m")
    assert shown and all((round(x["pris"], 6), x["sida"]) in valid for x in shown)


def test_price_change_uses_official_daily_close(api, demo_ctx):
    """Dagsförändringen jämförs med föregående dags officiella stängning – inte med en intradagsstapel."""
    closes = set(demo_ctx.store.get_prices("NQ=F")["close"].round(6))
    ch = {iv: api.bars({"ticker": ["NQ=F"], "interval": [iv]})["kurs"].get("foreg_stangning") for iv in saudade.INTERVALS}
    assert None not in ch.values() and all(round(v, 6) in closes for v in ch.values())
    assert ch["5m"] == ch["60m"] == ch["4h"] and ch["1d"] == ch["1wk"]


def test_volume_z_uses_only_data_until_alert_day(demo_ctx):
    px = demo_ctx.store.get_prices("AAPL")
    day = px.index[-5].strftime("%Y-%m-%d")
    v = px["volume"].dropna()
    v = v[v.index <= pd.Timestamp(day)]
    hist = v.iloc[-21:-1]
    want = (v.iloc[-1] - hist.mean()) / hist.std()
    assert saudade.volume_z(demo_ctx.store, "AAPL", day) == pytest.approx(want)
    assert saudade.volume_z(demo_ctx.store, "AAPL", None) is None


def test_proposals_only_approved_or_watch(demo_ctx):
    sig = [{"ticker": "A", "strategi": "s2_swing", "beslut": "GODKÄND", "slutligt": "KÖP", "status": "SIGNAL", "stop": 9.0,
            "skal": ["Likviditetsnivå: pdl"]},
           {"ticker": "B", "strategi": "s2_swing", "beslut": "AVVISAD", "slutligt": "BEHÅLL", "status": "SIGNAL"},
           {"ticker": "C", "strategi": "s1_intraday", "beslut": "INGEN ÅTGÄRD", "status": "BEVAKA",
            "skal": ["Väntar på trigger: stängning under 5"]},
           {"ticker": "D", "strategi": "s1_intraday", "beslut": "INGEN ÅTGÄRD", "status": "INGEN SETUP"}]
    out = saudade.proposals(sig, demo_ctx.config)["forslag"]
    assert [p["ticker"] for p in out] == ["A", "C"]
    assert out[0]["forslag"] == "KÖP" and out[0]["risk_per_affar"] == pytest.approx(0.01)
    assert out[1]["forslag"] == "BEVAKA" and out[1]["trigger"] == "stängning under 5"


# ------------------------------------------------------------ endpoints
def _json(x):
    return json.dumps(x, ensure_ascii=False, allow_nan=False, default=str)      # NaN/inf ger fel


def test_new_endpoints_return_valid_json(api):
    from terminal.server import ROUTES
    for path in ("/api/meta", "/api/proposals", "/api/calendar", "/api/expect", "/api/instruments", "/api/facit",
                 "/api/alerts", "/api/macrokeys"):
        assert path in ROUTES
        _json(getattr(api, ROUTES[path])({}))
    meta = api.meta({})
    assert set(meta["grupper"]) == {"Index", "Mag7", "Råvaror"} and meta["tidsramar"][2] == "4h"
    assert meta["risk_per_affar"]["s1_intraday"] == pytest.approx(0.005)


def test_bars_have_levels_markers_and_price(api):
    for iv in ("5m", "60m", "4h", "1d", "1wk"):
        b = api.bars({"ticker": ["NQ=F"], "interval": [iv]})
        _json(b)
        assert b["bars"] and {"nivastatus", "markorer", "kurs"} <= set(b)
        assert len(b["nivastatus"]) <= 10 and all(l["status"] in ("otestad", "svept") for l in b["nivastatus"])
        assert all(l["svep_t"] for l in b["nivastatus"] if l["status"] == "svept")
        last = b["bars"][-1][0]
        assert all(m["t"] <= last for m in b["markorer"])
        k = b["kurs"]
        assert k["senaste"] == pytest.approx(b["bars"][-1][4])
        if k["foreg_stangning"]:
            assert k["forandring"] == pytest.approx(k["senaste"] / k["foreg_stangning"] - 1)


def test_calendar_never_invents_forecasts(api):
    cal = api.calendar({})
    assert cal["rader"] and all(r["prognos"] is None for r in cal["rader"])
    assert all(r["status"] in ("publicerad", "kommande") for r in cal["rader"])
    up = [r for r in cal["rader"] if r["status"] == "kommande"]
    assert all(r["utfall"] is None for r in up)


def test_expectations_structure(api):
    e = api.expect({"ticker": ["NQ=F"]})
    assert set(e["horisonter"]) == {"vecka", "manad", "kvartal"}
    v = e["horisonter"]["vecka"]
    assert v["dagar"] == 5 and v["intervall"]["lag"] < v["intervall"]["senaste"] < v["intervall"]["hog"]
    assert all(h["typ"] in ("Makro", "Geopolitik", "Bolag", "Flöde") for h in v["handelser"])
    near = v["nara_nivaer"]
    if near.get("over"):
        assert near["over"]["avstand"] > 0
    if near.get("under"):
        assert near["under"]["avstand"] < 0
    assert api.expect({"ticker": ["FINNS-INTE"]})["saknas"] is True


def test_instruments_macro_and_datastatus(api):
    ins = api.instruments({})
    assert {c["ticker"] for c in ins["kort"]} <= set(saudade.CARD_TICKERS) and ins["kort"]
    assert [p["par"] for p in ins["par"]][0] == "NQ=F – ES=F"
    mk = api.macrokeys({})
    assert {r["serie"] for r in mk["nyckeltal"]["USA"]} == {"DFEDTARU", "CPIAUCSL", "UNRATE", "DGS10"}
    assert [p["lopt"] for p in mk["kurvor"]["SE"]] == ["2 år", "5 år", "10 år"]
    ds = api.datastatus({})
    assert set(ds["status"]) == {"aktuell", "fordrojda"}


def test_outlook_consensus_has_shares(demo_ctx):
    from analysis.outlooks import api_payload
    p = api_payload(demo_ctx.store, ["NQ=F"])
    for k in p["konsensus"]:
        for h in ("vecka", "manad", "kvartal", "ar"):
            if k[h]:
                assert 0 <= k[h]["andel_upp"] <= 1 and k[h]["andel_upp"] + k[h]["andel_ned"] <= 1 + 1e-9


# ------------------------------------------------------------ export (GitHub Pages)
def test_static_export_contains_everything(demo_ctx, tmp_path):
    from terminal.export import ENDPOINTS, export_terminal, read_static
    res = export_terminal(demo_ctx, tmp_path / "site" / "index.html")
    html = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    data = read_static(html)
    for e in ENDPOINTS:
        assert f"/api/{e}" in data
    assert set(saudade.CHART_TICKERS) <= set(data["expect"])
    for iv in saudade.INTERVALS:
        assert f"NQ=F|{iv}" in data["bars"] and "nivastatus" in data["bars"][f"NQ=F|{iv}"]
    assert "/*STATIC_DATA*/" not in html and res["storlek_mb"] < 15
    # fristående: inga externa skript, typsnitt eller stilmallar
    assert not re.search(r"<script[^>]+src=|<link[^>]+href=|@import|fonts\.googleapis|cdn\.", html)
    assert "Beslutsunderlag – inte finansiell rådgivning" in html and "SAUDADE" in html
    assert "localStorage" in html and np.isfinite(res["storlek_mb"])
