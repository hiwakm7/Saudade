"""Köp-/säljläget i rapporterna: tydlig skala, historiska utfall utan framtidsdata, nivåer med regler."""
import numpy as np
import pandas as pd
import pytest

from analysis import bias


def test_scale_thresholds():
    assert bias.lage_of(5.2) == bias.STRONG_BUY and bias.lage_of(2.0) == bias.BUY
    assert bias.lage_of(1.9) == bias.NEUTRAL and bias.lage_of(-2.0) == bias.SELL
    assert bias.lage_of(-6) == bias.STRONG_SELL
    assert bias.short_label({"lage": bias.NEUTRAL, "poang": -1.3}).endswith("↘")


def _trend(n=900, drift=0.0008, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2022-01-03", periods=n)
    return pd.Series(100 * np.exp(np.cumsum(drift + rng.normal(0, 0.01, n))), index=idx)


def test_analogs_use_only_completed_periods():
    s = _trend()
    a = bias.analogs(s, "vecka", rate=False)
    assert a and a["n"] >= 60 and abs(a["p_upp"] + a["p_ned"] + a["p_sidled"] - 1) < 1e-9
    # att ändra de sista 5 dagarna (framtiden för den senaste perioden) får inte ändra utfallsstatistiken
    s2 = s.copy()
    s2.iloc[-5:] *= 1.5
    b = bias.analogs(s2, "vecka", rate=False)
    assert b["n"] == a["n"] and abs(b["q50"] - a["q50"]) < 0.002


def test_trend_factor_direction():
    up, dn = bias.trend_factor(_trend(drift=0.002)), bias.trend_factor(_trend(drift=-0.002))
    assert up["poang"] > 0 > dn["poang"]


def test_watch_levels_follow_strategy_rules():
    above = [{"namn": "PDH", "pris": 110.0, "tidsram": "dag"}]
    below = [{"namn": "PDL", "pris": 90.0, "tidsram": "dag"}]
    w = bias.watch_levels(100.0, above, below, bias.NEUTRAL, rate=False)
    assert "kroppen över 110,00 = brott uppåt" in w[0]["upp"] and "Veke över 110,00" in w[0]["ned"]
    assert "kroppen under 90,00 = brott nedåt" in w[1]["ned"] and "Veke under 90,00" in w[1]["upp"]


@pytest.fixture()
def demo(tmp_path):
    from core.base_agent import Context
    from core.bus import MessageBus
    from core.config import load_config
    from core.storage import Storage
    from main import AGENTS
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp_path / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp_path / "reports")
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    for aid in ("02", "03", "05", "01"):
        AGENTS[aid](ctx).run()
    return ctx


def test_reports_show_stance_first(demo):
    from analysis.reports import summary_notify_lines, write_reports
    rep = write_reports(demo, "vecka")
    s = rep["_summary"]
    assert s["avsnitt"][0]["id"] == "lage" and s["_lage"]
    r = s["_lage"][0]
    assert r["lage"] in (bias.STRONG_BUY, bias.BUY, bias.NEUTRAL, bias.SELL, bias.STRONG_SELL)
    assert all(-2.5 <= f["poang"] <= 2.5 for f in r["faktorer"])
    assert abs(sum(f["poang"] for f in r["faktorer"]) - r["poang"]) < 0.05
    assert rep["_full"]["avsnitt"][0]["id"] == "lage"
    tab = next(b for b in s["avsnitt"][1]["block"] if b["typ"] == "tabell")
    assert tab["kolumner"][-1] == "Läge"
    lines = summary_notify_lines(s, {})
    assert lines[0].startswith("Köp- eller säljläge") and len("\n".join(lines)) < 3500
    assert "Köp- eller säljläge" in open(rep["sammanfattning"], encoding="utf-8").read()
