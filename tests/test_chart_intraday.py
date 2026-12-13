"""Extra 5m/60m-staplar för terminalens graf (Mag7 och OMXS30): hämtas bara inom handelstid,
utom när historik saknas helt. Påverkar inte strategiernas instrumentlistor."""
import pandas as pd
import pytest

from agents.agent_02_datainsamlare import Agent02Datainsamlare
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage

MAG7 = ["AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA"]


@pytest.fixture()
def agent(tmp_path):
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    cfg["market"]["pause_between_calls"] = 0
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    cfg["general"]["demo_mode"] = False
    return Agent02Datainsamlare(ctx)


def _seed(agent, tickers, interval):
    idx = pd.date_range("2026-12-01 15:00", periods=3, freq="5min", tz="UTC")
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1}, index=idx)
    for t in tickers:
        agent.store.upsert_bars(t, interval, df)


def test_config_lists_mag7_and_omx(agent):
    groups = agent.cfg.get_path("market.chart_intraday")
    tickers = [t for g in groups for t in g["tickers"]]
    assert set(MAG7) <= set(tickers) and "^OMX" in tickers


def test_missing_history_is_fetched_outside_session(agent):
    saturday = pd.Timestamp("2026-12-12 12:00", tz="UTC")
    assert set(agent._chart_symbols("5m", saturday)) == set(MAG7 + ["^OMX"])


def test_outside_session_skips_symbols_with_history(agent):
    _seed(agent, MAG7 + ["^OMX"], "60m")
    saturday = pd.Timestamp("2026-12-12 12:00", tz="UTC")
    night = pd.Timestamp("2026-12-10 03:00", tz="UTC")          # onsdag 04:00 i Stockholm
    assert agent._chart_symbols("60m", saturday) == []
    assert agent._chart_symbols("60m", night) == []


def test_inside_session_per_exchange(agent):
    _seed(agent, MAG7 + ["^OMX"], "5m")
    us_open = pd.Timestamp("2026-12-10 16:00", tz="UTC")       # 11:00 New York, 17:00 Stockholm
    se_only = pd.Timestamp("2026-12-10 09:00", tz="UTC")       # 04:00 New York, 10:00 Stockholm
    us_late = pd.Timestamp("2026-12-10 21:30", tz="UTC")       # 16:30 New York – efter stängning, inom marginal
    assert set(agent._chart_symbols("5m", us_open)) == set(MAG7 + ["^OMX"])
    assert agent._chart_symbols("5m", se_only) == ["^OMX"]
    assert set(agent._chart_symbols("5m", us_late)) == set(MAG7)


def test_strategy_instruments_unchanged(agent):
    s1 = agent.cfg.get_path("strategies.s1_intraday.instruments")
    s2 = agent.cfg.get_path("strategies.s2_swing.instruments")
    assert not set(MAG7) & set(s1) and not set(MAG7) & set(s2)


def test_fomc_events_only_decision_days(agent):
    """FOMC kommer bara från Feds beslutsdagar i config; dagliga FRED-datum rensas bort."""
    daily = [pd.Timestamp("2026-12-01 19:00", tz="UTC") + pd.Timedelta(days=i) for i in range(20)]
    agent.store.upsert_events("FOMC", daily, "FRED")
    agent._fomc_events()
    ev = agent.store.get_events(["FOMC"])
    days = set(agent.cfg.get_path("events.fomc_decision_days"))
    assert set(ev["ts"].dt.tz_convert("America/New_York").dt.strftime("%Y-%m-%d")) == days
    assert (ev["ts"].dt.tz_convert("America/New_York").dt.strftime("%H:%M") == "14:00").all()
    assert "FOMC" not in agent.cfg.get_path("events.fred_release_ids")
