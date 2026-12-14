"""Tester som körs helt offline:  python -m pytest -q"""
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from agents import AGENTS
from agents.agent_04_drift import PIPELINE, Supervisor
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage
from data_sources.macro import parse_jsonstat2, rate_decisions
from data_sources.universe import to_yahoo
from strategy.backtester import run_backtest


@pytest.fixture()
def ctx(tmp_path):
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    store = Storage(cfg["general"]["db_path"])
    return Context(cfg, store, MessageBus(store))


def test_full_cycle_demo(ctx):
    for aid in PIPELINE:
        r = AGENTS[aid](ctx).run()
        assert r.ok, f"agent {aid}: {r.error}"
    assert (ctx.reports_dir / "senaste_rapport.html").exists()
    res = AGENTS["06"](ctx).step(send=False)
    assert res["fil"].endswith(".html")


def test_backtest_has_no_lookahead():
    idx = pd.bdate_range("2020-01-01", periods=300)
    close = pd.Series(np.linspace(100, 200, 300), index=idx)
    px = pd.DataFrame({"close": close, "adj_close": close})
    # "fuskstrategi" som vet morgondagens avkastning – får INTE ge vinst samma dag
    cheat = (close.shift(-1) > close).astype(float)
    res = run_backtest(px, cheat, 0, 0)
    assert res.positions.iloc[1:].equals(cheat.shift(1).iloc[1:])


def test_ticker_mapping():
    assert to_yahoo("BRK.B", "sp500") == "BRK-B"
    assert to_yahoo("VOLV B", "omxs30") == "VOLV-B.ST"
    assert to_yahoo("ABB.ST", "omxs30") == "ABB.ST"


def test_jsonstat2_parser():
    j = {"id": ["ContentsCode", "Tid"], "size": [1, 3], "role": {"time": ["Tid"]},
         "dimension": {"Tid": {"category": {"index": {"2024M01": 0, "2024M02": 1, "2024M03": 2}}}},
         "value": [1.0, 2.0, 3.0]}
    s = parse_jsonstat2(j)
    assert list(s.values) == [1.0, 2.0, 3.0]
    assert s.index[1] == pd.Timestamp("2024-02-01")


def test_rate_decisions():
    s = pd.Series([2.0, 2.0, 2.25, 2.25, 2.0], index=pd.date_range("2024-01-01", periods=5))
    d = rate_decisions(s)
    assert list(d["forandring_procentenheter"]) == [0.25, -0.25]


def test_weekly_schedule(ctx):
    sup = Supervisor(ctx, AGENTS)
    tz = ZoneInfo("Europe/Stockholm")
    assert sup.weekly_due(datetime(2026, 12, 13, 10, 5, tzinfo=tz))       # söndag 10:05
    assert not sup.weekly_due(datetime(2026, 12, 13, 9, 55, tzinfo=tz))   # söndag 09:55: inte än
    assert not sup.weekly_due(datetime(2026, 12, 16, 12, 0, tzinfo=tz))  # onsdag: för sent
    ctx.store.job_done("veckorapport")
    assert not sup.weekly_due(datetime.now(tz))                           # redan skickad


def test_risk_rejects_big_drawdown(ctx):
    from agents.agent_01_riskmanager import Agent01Riskmanager
    a = Agent01Riskmanager(ctx)
    a.r = ctx.config["risk"]
    sig = {"ticker": "SPY", "action": "KÖP", "malexponering": 1.0, "dagar_i_lage": 5,
           "backtest": {"max_drawdown": -0.6, "antal_affarer": 40, "sharpe": 0.8},
           "backtest_is": {}, "backtest_oos": {}}
    r = a._review(sig, {}, {"risk_off": 0, "flaggor": []})
    assert r["beslut"] == "AVVISAD" and r["slutligt_forslag"] == "BEHÅLL"


def test_terminal_api_valid_json(ctx):
    import json
    from terminal.server import Api, ROUTES
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    api = Api(ctx)
    queries = {"bars": [{"ticker": ["NQ=F"], "interval": ["5m"]}, {"ticker": ["SPY"], "interval": ["1d"]},
                        {"ticker": ["GC=F"], "interval": ["4h"]}, {"ticker": ["AAPL"], "interval": ["1wk"]}],
               "macro": [{"serie": ["DGS10"]}], "news": [{"ticker": ["MARKNAD"]}], "insider": [{"land": ["Sverige"]}]}
    for path, method in ROUTES.items():
        for q in queries.get(method, [{}]):
            data = getattr(api, method)(q)
            json.dumps(data, allow_nan=False, default=str)   # NaN/Infinity skulle krascha webbläsarens JSON.parse
    b = api.bars({"ticker": ["NQ=F"], "interval": ["5m"]})["bars"]
    assert b and 1.7e9 < b[-1][0] < 2.2e9                    # tidsstämplar i sekunder (inte µs/ns)


def test_history_backfill_and_forward(ctx):
    """Bakåtfyllning flyttar sig bakåt för varje körning, prognoser sparas och data växer framåt."""
    a2 = AGENTS["02"](ctx)
    a2.step(force=True)
    c1 = ctx.store.kv_get("finra:backfill")
    n1 = len(ctx.store.get_daily_metric("SPY", "dp_short_ratio"))
    a2.step(force=True, only=["darkpool"])
    c2 = ctx.store.kv_get("finra:backfill")
    n2 = len(ctx.store.get_daily_metric("SPY", "dp_short_ratio"))
    assert c2 < c1 and n2 > n1                                   # går bakåt i tiden, fler dagar
    ev = ctx.store.get_events(["NFP"])
    assert ev["ts"].min().year <= 2024                            # kalendern täcker historiken
    for aid in ["03", "05", "01"]:
        assert AGENTS[aid](ctx).run().ok
    assert ctx.store.kv_keys("fc:")                               # prognoser sparade för senare uppföljning
    assert ctx.store.get_daily_metric("QQQ", "gex_total_gex_mdr").size >= 1   # gamma sparas som historik


def test_risk_uses_forward_results(ctx, monkeypatch):
    import pandas as pd
    from agents.agent_01_riskmanager import Agent01Riskmanager
    from core import freshness
    # testet gäller framåttestet, inte datans ålder: lås klockan till en lördag (marknaden stängd)
    monkeypatch.setattr(freshness, "now_utc", lambda: pd.Timestamp("2026-12-12 12:00", tz="UTC"))
    a = Agent01Riskmanager(ctx)
    a.r = ctx.config["risk"]
    a._facit = {"s1_intraday": {"stangda": 12, "traffsakerhet": 0.25, "snitt_r": -0.4, "total_r": -4.8}}
    sig = {"ticker": "NQ=F", "action": "KÖP", "strategi": "s1_intraday", "typ": "trade", "malexponering": 1.0,
           "backtest": {"max_drawdown": -0.05, "antal_affarer": 40, "sharpe": 1.0, "snitt_r": 0.3},
           "backtest_is": {}, "backtest_oos": {}, "historik_dagar": 200}
    r = a._review(sig, {}, {"risk_off": 0, "flaggor": []})
    assert r["beslut"] == "NEDGRADERAD"
    assert any("Framåttest" in o["text"] for o in r["invandningar"])
