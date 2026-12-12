"""Del A: analysunderlag (säsong, händelser, historik, price action, intervall, diagram) på syntetisk data."""
import numpy as np
import pandas as pd
import pytest

from analysis import charts, event_study, expected_range, history_stats, price_action, seasonality
from analysis.market_data import series_of
from core.storage import Storage


@pytest.fixture()
def store(tmp_path):
    return Storage(tmp_path / "a.db")


def _put_prices(store, ticker, close: pd.Series, spread=0.005):
    df = pd.DataFrame({"open": close.shift(1).fillna(close.iloc[0]), "high": close * (1 + spread),
                       "low": close * (1 - spread), "close": close, "adj_close": close, "volume": 1e6})
    store.upsert_prices(ticker, df)


def _january_only(start="2010-01-01", end="2024-12-31"):
    """Stiger 0,1 % per handelsdag i januari, oförändrad resten av året."""
    idx = pd.bdate_range(start, end)
    r = np.where(idx.month == 1, 0.001, 0.0)
    return pd.Series(100 * np.exp(np.cumsum(r)), index=idx)


# ---------------------------------------------------------------- A1 säsong
def test_seasonality_months_weekdays_opex(store):
    _put_prices(store, "X", _january_only())
    res = seasonality.seasonality(store, "X")
    jan, feb = res["manad"][0], res["manad"][1]
    assert jan["namn"] == "jan" and jan["median"] > 0.015 and jan["andel_pos"] == 1.0
    assert abs(feb["median"]) < 1e-9 and feb["andel_pos"] == 0.0
    assert jan["n"] == 14 and not jan["for_lite"]       # 2011–2024 (jan 2010 saknar föregående månad)
    assert [r["namn"] for r in res["veckodag"]] == ["måndag", "tisdag", "onsdag", "torsdag", "fredag"]
    opex, other = res["opex"]
    assert 170 <= opex["n"] <= 180 and other["n"] > opex["n"]
    assert res["period"].startswith("2010-01-01")


def test_seasonal_outlook_counts_years_and_flags_small_n(store):
    _put_prices(store, "X", _january_only())
    out = seasonality.seasonal_outlook(store, "X", "manad", today=pd.Timestamp("2025-01-02"))
    assert out["n"] == 15 and out["period"] == "2010–2024" and out["andel_pos"] == 1.0
    assert out["median"] == pytest.approx(np.exp(0.001 * 20) - 1, rel=0.2)
    short = _january_only("2022-01-01", "2024-12-31")
    _put_prices(store, "Y", short)
    o2 = seasonality.seasonal_outlook(store, "Y", "vecka", today=pd.Timestamp("2025-01-02"))
    assert o2["n"] < 8 and o2["for_lite"]
    with pytest.raises(ValueError):
        seasonality.seasonal_outlook(store, "X", "år")


# ---------------------------------------------------------------- A2 händelser
def test_event_study_macro_and_rate(store):
    idx = pd.bdate_range("2020-01-01", "2023-12-31")
    ev_days = [d for d in idx if d.day <= 7 and d.weekday() == 4][:30]          # 30 "NFP"-fredagar
    r = pd.Series(0.0, index=idx)
    r[ev_days] = 0.02
    _put_prices(store, "NQ=F", pd.Series(100 * np.exp(np.cumsum(r)), index=idx))
    store.upsert_events("NFP", [pd.Timestamp(d.year, d.month, d.day, 8, 30, tz="America/New_York") for d in ev_days], "test")
    res = event_study.event_reaction(store, "NQ=F", "NFP", now=pd.Timestamp("2024-06-01", tz="UTC"))
    assert res["n"] == 30 and not res["for_lite"]
    assert res["samma_dag"]["median"] == pytest.approx(np.exp(0.02) - 1, rel=1e-6)
    assert res["samma_dag"]["andel_upp"] == 1.0 and res["nasta_dag"]["median"] == pytest.approx(0, abs=1e-12)
    # ränta i procentenheter
    store.upsert_series("FRED", "DGS10", pd.Series(np.cumsum(r.to_numpy()) * 5 + 3, index=idx), "10 år")
    rr = event_study.event_reaction(store, "DGS10", "NFP", now=pd.Timestamp("2024-06-01", tz="UTC"))
    assert rr["ranta"] and rr["samma_dag"]["median"] == pytest.approx(0.1)


def test_earnings_after_close_reacts_next_day(store):
    idx = pd.bdate_range("2023-01-02", "2024-12-31")
    rep = [pd.Timestamp("2023-04-25"), pd.Timestamp("2023-07-25"), pd.Timestamp("2023-10-24")]
    r = pd.Series(0.0, index=idx)
    for d in rep:
        r[idx[idx.searchsorted(d) + 1]] = -0.05                    # rörelsen kommer dagen efter rapporten
    _put_prices(store, "AAPL", pd.Series(100 * np.exp(np.cumsum(r)), index=idx))
    store.upsert_events("RAPPORT AAPL", [pd.Timestamp(d.year, d.month, d.day, 16, 30, tz="America/New_York") for d in rep], "t")
    res = event_study.earnings_study(store, ["AAPL"], now=pd.Timestamp("2025-01-01", tz="UTC"))[0]
    assert res["n"] == 3 and res["for_lite"]                       # n < 8 ska flaggas
    assert res["samma_dag"]["median"] == pytest.approx(np.exp(-0.05) - 1)
    assert res["samma_dag"]["andel_upp"] == 0.0


def test_future_events_are_ignored(store):
    _put_prices(store, "ES=F", _january_only("2023-01-01", "2024-12-31"))
    store.upsert_events("CPI", [pd.Timestamp("2030-01-10 08:30", tz="America/New_York")], "t")
    assert event_study.event_reaction(store, "ES=F", "CPI")["n"] == 0


# ---------------------------------------------------------------- A3 historik
def _random_walk(seed=1, n=3000, vol=0.01):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2012-01-02", periods=n)
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0002, vol, n))), index=idx)


def test_history_stats_distribution_vol_drawdown_analogs(store):
    s = _random_walk()
    _put_prices(store, "GC=F", s)
    h = history_stats.history_stats(store, "GC=F")
    m = h["fordelning"]["manad"]
    assert m["n"] > 100 and m["p05"] < m["median"] < m["p95"] and 0 <= m["nu_percentil"] <= 100
    assert m["nu"] == pytest.approx(s.iloc[-1] / s.iloc[-22] - 1)
    v = h["volatilitet"]
    assert v["regim"] in ("låg", "normal", "hög") and 0 <= v["percentil"] <= 100
    assert h["nedgang"]["max"] < 0 and h["nedgang"]["nu"] <= 0
    a = h["analogier"]
    assert len(a["analogier"]) == 5
    dates = [pd.Timestamp(x["datum"]) for x in a["analogier"]]
    assert all(abs((x - y).days) > 60 for i, x in enumerate(dates) for y in dates[i + 1:])
    assert all(d <= s.index[-64] for d in dates)                  # utfallet efter ett kvartal är känt
    x = a["analogier"][0]
    i = s.index.get_loc(pd.Timestamp(x["datum"]))
    assert x["efter_vecka"] == pytest.approx(s.iloc[i + 5] / s.iloc[i] - 1)


def test_history_stats_short_series_flagged(store):
    _put_prices(store, "META", _random_walk(n=150))
    h = history_stats.history_stats(store, "META")
    assert h["fordelning"]["kvartal"]["for_lite"] and h["analogier"]["for_lite"]


# ---------------------------------------------------------------- A4 price action
def test_price_action_trend_atr_levels(store):
    idx = pd.bdate_range("2023-01-02", periods=300)
    t = np.arange(300)
    s = pd.Series(100 + 0.1 * t + 3 * np.sin(t / 5), index=idx)        # stigande sicksack
    _put_prices(store, "NQ=F", s, spread=0.01)
    pa = price_action.price_action(store, "NQ=F")
    assert pa["trend"]["upptrend"] and "högre toppar" in pa["trend"]["struktur"]
    assert pa["atr14"] > 0 and pa["niva"]["dag"]["lage"] in ("över högsta", "under lägsta", "inom intervallet")
    assert set(pa["niva"]) == {"dag", "vecka", "manad"}
    assert pa["gap"] == pytest.approx(0.0, abs=1e-9)                   # öppning = föregående stängning


def test_strategy_view_reads_signals_and_journal(store, tmp_path):
    from core.config import load_config
    cfg = load_config(demo=True)
    now = pd.Timestamp.now(tz="UTC")
    store.journal_add({"id": "a", "strategy": "s1_intraday", "ticker": "NQ=F", "direction": "LÅNG",
                       "opened": now.isoformat(), "entry": 100, "stop": 99, "target": 102})
    store.journal_close("a", "MÅL", now.isoformat(), 102, 2.0)
    sig = [{"ticker": "NQ=F", "strategi": "s1_intraday", "tidsram": "5m", "status": "BEVAKA", "action": "BEHÅLL",
            "skal": ["Väntar på trigger: stängning över 21000"], "_risk": {"beslut": "INGEN ÅTGÄRD"},
            "senaste_affarer": [{"sweep_ts": str(now - pd.Timedelta(hours=3)), "level": "pdh", "direction": -1, "r": 1.0}]}]
    v = price_action.strategy_view(store, cfg, sig, "NQ=F", now - pd.Timedelta(days=1))
    assert v["signaler"][0]["trigger"] == "stängning över 21000"
    assert v["svep"] and v["svep"][0]["riktning"] == "KORT"
    assert v["facit"]["s1_intraday"]["stangda"] == 1


# ---------------------------------------------------------------- A5 intervall
def test_expected_range_matches_formula(store):
    s = _random_walk(seed=3)
    _put_prices(store, "ES=F", s)
    er = expected_range.expected_ranges(store, "ES=F", lookback=60)
    sd = np.log(s).diff().dropna().iloc[-60:].std()
    w = er["vecka"]
    assert w["hog1"] == pytest.approx(s.iloc[-1] * np.exp(sd * np.sqrt(5)))
    assert w["lag2"] == pytest.approx(s.iloc[-1] * np.exp(-2 * sd * np.sqrt(5)))
    assert w["lag2"] < w["lag1"] < w["senaste"] < w["hog1"] < w["hog2"]
    assert er["kvartal"]["hog1"] > er["manad"]["hog1"] > w["hog1"]
    assert "inte en prognos" in w["etikett"]


def test_expected_range_rate_in_points(store):
    idx = pd.bdate_range("2020-01-01", periods=200)
    store.upsert_series("FRED", "DGS10", pd.Series(4 + 0.05 * np.sin(np.arange(200)), index=idx), "10 år")
    er = expected_range.expected_ranges(store, "DGS10")
    s = series_of(store, "DGS10")
    sd = s.diff().dropna().iloc[-60:].std()
    assert er["manad"]["hog1"] - er["manad"]["senaste"] == pytest.approx(sd * np.sqrt(21))


# ---------------------------------------------------------------- A6 diagram
def test_charts_are_written(store, tmp_path):
    s = _random_walk()
    _put_prices(store, "NQ=F", s)
    _put_prices(store, "ES=F", _random_walk(seed=2))
    px = store.get_prices("NQ=F")
    files = [
        charts.price_levels_chart("NQ=F", px, [("PDH", float(s.iloc[-1]) * 1.01)], tmp_path / "p.png"),
        charts.normalized_chart({"NQ": s, "ES": series_of(store, "ES=F")}, "NQ mot ES", tmp_path / "n.png"),
        charts.correlation_chart(pd.DataFrame(np.eye(2), index=["A", "B"], columns=["A", "B"]), "Korr", tmp_path / "c.png"),
        charts.seasonal_chart(seasonality.seasonality(store, "NQ=F")["manad"], "Säsong", tmp_path / "s.png"),
        charts.reaction_chart([{"handelse": "CPI", "ticker": "NQ=F", "ranta": False, "n": 3,
                                "samma_dag": {"median": 0.01}}], "Reaktion", tmp_path / "r.png"),
        charts.distribution_chart(history_stats.history_stats(store, "NQ=F")["fordelning"]["manad"]["_varden"],
                                  0.01, "Fördelning", tmp_path / "d.png"),
    ]
    from pathlib import Path
    assert all(Path(f).stat().st_size > 1000 for f in files)


# ---------------------------------------------------------------- agent 02: rapporthistorik
def test_earnings_history_demo_and_yahoo_block(tmp_path, monkeypatch):
    from agents.agent_02_datainsamlare import Agent02Datainsamlare
    from core.base_agent import Context
    from core.bus import MessageBus
    from core.config import load_config
    from data_sources import market
    from data_sources.yahoo_guard import YahooGuard
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "d.db")
    st = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, st, MessageBus(st))
    Agent02Datainsamlare(ctx).step(force=True, only=["events"])
    ev = st.get_events(["RAPPORT AAPL"])
    assert (ev["ts"] < pd.Timestamp.now(tz="UTC")).sum() >= 8      # historiska rapporter i demoläget
    # live: Yahoo spärrat → inga anrop till yfinance
    cfg["general"]["demo_mode"] = False
    cfg["macro"]["fred"]["api_key_env"] = "INGEN_NYCKEL_I_TEST"
    YahooGuard(st).record_429()
    called = []
    monkeypatch.setattr(market, "fetch_earnings_history", lambda t, limit=24: called.append(t) or [])
    monkeypatch.setattr(market, "fetch_earnings_dates", lambda t: called.append(t) or [])
    Agent02Datainsamlare(ctx).step(force=True, only=["events"])
    assert called == []
