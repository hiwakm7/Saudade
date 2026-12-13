"""Agent 00:s tillsyn: tidsgräns mot loopar, nytt försök, och kontroller av agenternas resultat."""
import time

import pandas as pd
import pytest

from core import supervision as sv
from core.base_agent import BaseAgent, Context
from core.bus import RISK_REVIEW, SIGNALS, MessageBus
from core.config import load_config
from core.storage import Storage


@pytest.fixture()
def ctx(tmp_path):
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    cfg.setdefault("ops", {})["cloud_retry_wait_seconds"] = 0
    store = Storage(cfg["general"]["db_path"])
    return Context(cfg, store, MessageBus(store))


class Hang(BaseAgent):
    agent_id, name = "98", "Hänger"
    calls = 0

    def step(self):
        type(self).calls += 1
        time.sleep(5)
        return {}


class Flaky(BaseAgent):
    agent_id, name = "97", "Tillfälligt fel"
    calls = 0

    def step(self):
        type(self).calls += 1
        if type(self).calls == 1:
            raise RuntimeError("tillfälligt nätverksfel")
        return {"ok": True}


def test_timeout_stops_hanging_agent_without_retry(ctx):
    ctx.config["ops"]["timeout_seconds"] = {"98": 1}
    t = time.time()
    res = sv.run_guarded(Hang, ctx, "98")
    assert not res.ok and "AgentTimeout" in res.error and time.time() - t < 4
    assert Hang.calls == 1                                         # ingen omstart av en agent som loopar
    hb = ctx.store.get_heartbeats()
    assert hb[hb.agent == "98"].status.iloc[0] == "FEL"


def test_retry_once_on_transient_error(ctx):
    res = sv.run_guarded(Flaky, ctx, "97")
    assert res.ok and Flaky.calls == 2


def test_daily_fomc_dates_are_flagged(ctx):
    ctx.store.upsert_events("FOMC", [pd.Timestamp("2026-01-01 19:00", tz="UTC") + pd.Timedelta(days=i)
                                     for i in range(40)], "FRED")
    f = sv.check_data(ctx.store, ctx.config, pd.Timestamp("2026-12-13", tz="UTC"))
    assert any(x["niva"] == "FEL" and "FOMC" in x["text"] for x in f)


def test_future_prices_are_flagged(ctx):
    df = pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "adj_close": [1.0], "volume": [1]},
                      index=pd.to_datetime(["2030-01-01"]))
    ctx.store.upsert_prices("XYZ", df)
    f = sv.check_data(ctx.store, ctx.config, pd.Timestamp("2026-12-13", tz="UTC"))
    assert any(x["kontroll"] == "framtidsdata" and "XYZ" in x["text"] for x in f)


def _signals(ctx, sigs):
    ctx.bus.publish("05", "*", SIGNALS, {"signals": sigs})


def test_inconsistent_and_future_signals_are_flagged(ctx):
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)
    now = pd.Timestamp.now(tz="UTC")
    _signals(ctx, [
        {"ticker": "NQ=F", "strategi": "s1", "typ": "trade", "action": "KÖP", "entry": 100, "stop": 101, "mal": 105},
        {"ticker": "ES=F", "strategi": "s1", "typ": "trade", "action": "SÄLJ", "entry": 100, "stop": 102, "mal": 95,
         "signaltid": (now + pd.Timedelta(days=2)).isoformat()},
        {"ticker": "GC=F", "strategi": "s2", "typ": "trade", "action": "KÖP", "entry": 100, "stop": 98, "mal": 106}])
    f = sv.check_signals(ctx.bus, since, now)
    assert [x["kontroll"] for x in f] == ["signal", "framtidsläcka"]
    assert "NQ=F" in f[0]["text"] and "ES=F" in f[1]["text"]


def test_unreviewed_signal_is_flagged(ctx):
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)
    _signals(ctx, [{"ticker": "NQ=F", "strategi": "s1", "action": "KÖP", "status": "NY SIGNAL"},
                   {"ticker": "ES=F", "strategi": "s1", "action": "SÄLJ", "status": "NY SIGNAL"}])
    assert sv.check_risk(ctx.bus, since)[0]["kontroll"] == "granskning"      # ingen granskning alls
    ctx.bus.publish("01", "*", RISK_REVIEW, {"signalgranskning": [{"ticker": "NQ=F", "strategi": "s1",
                                                                   "max_positionsstorlek": 0.05}]})
    f = sv.check_risk(ctx.bus, since)
    assert len(f) == 1 and "ES=F" in f[0]["text"]


def test_message_flood_means_possible_loop(ctx):
    since = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)
    for i in range(12):
        ctx.bus.publish("03", "*", "volume.alert", {"i": i})
    f = sv.check_message_flood(ctx.bus, since, limit=10)
    assert len(f) == 1 and f[0]["agent"] == "03" and f[0]["kontroll"] == "loop"


def test_same_error_three_runs_is_escalated(ctx):
    err = [{"niva": "FEL", "agent": "02", "kontroll": "fel", "text": "källa X svarar inte"}]
    assert sv.track_repeats(ctx.store, err, None) == []
    assert sv.track_repeats(ctx.store, err, None) == []
    assert sv.track_repeats(ctx.store, err, None)[0]["kontroll"] == "upprepat fel"
    assert sv.track_repeats(ctx.store, [], None) == []                       # försvinner när felet är borta


def test_agent_not_run_is_flagged_and_notify_dedupes(ctx):
    sv.mark_run_start(ctx.store)
    res = sv.audit(ctx, ["02"])
    assert res["status"] == "FEL" and any("körde inte" in f["text"] for f in res["fynd"])
    first = sv.to_notify(ctx.store, res)
    assert first and sv.to_notify(ctx.store, res) == []                      # samma fynd notiseras inte igen


def _bars(ctx, t, last):
    idx = pd.date_range(end=last, periods=3, freq="5min", tz="UTC")
    ctx.store.upsert_bars(t, "5m", pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}, index=idx))


def test_stale_prices_flagged_only_when_market_open(ctx):
    _bars(ctx, "NQ=F", "2026-12-11 21:55")                       # fredag strax före stängning
    sat = pd.Timestamp("2026-12-12 12:00", tz="UTC")             # lördag: terminer stängda
    mon = pd.Timestamp("2026-12-14 10:00", tz="UTC")             # måndag: öppen
    assert not [f for f in sv.check_freshness(ctx.store, ctx.config, sat) if "NQ=F" in f["text"]]
    f = [f for f in sv.check_freshness(ctx.store, ctx.config, mon) if "NQ=F" in f["text"]]
    assert f and f[0]["niva"] == "FEL" and "gammal fast marknaden är öppen" in f[0]["text"]


def test_old_news_flagged(ctx):
    with ctx.store.conn() as c:
        c.execute("INSERT INTO news (id, ticker, published, title, link, source, impact) VALUES (?,?,?,?,?,?,?)",
                  ("n1", "AAPL", "2026-12-10T08:00:00+00:00", "Gammal rubrik", "x", "test", "mid"))
    f = [x for x in sv.check_freshness(ctx.store, ctx.config, pd.Timestamp("2026-12-14 10:00", tz="UTC"))
         if x["kontroll"] == "nyheter"]
    assert f and f[0]["niva"] == "FEL" and "timmar gammal" in f[0]["text"]
