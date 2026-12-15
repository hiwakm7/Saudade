"""Dags- och veckoanalyser: fyra avsnitt i demoläget, schemaläggning och notislängd."""
import json
import re

import pandas as pd
import pytest

from agents import AGENTS
from agents.agent_04_drift import PIPELINE
from analysis.daily_report import JOB, daily_due, write_daily_report
from analysis.market_story import DISCLAIMER, build_market_analysis, notify_lines
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage

RUBRIKER = ["Vad rörde marknaden", "Vad kan vi förvänta oss framåt", "Så agerar vi", "Mest aktuella"]


@pytest.fixture(scope="module")
def demo_ctx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("story")
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp / "reports")
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    return ctx


@pytest.mark.parametrize("period", ["dag", "vecka"])
def test_analysis_has_four_sections_without_nan(demo_ctx, period):
    a = build_market_analysis(demo_ctx.store, demo_ctx.universe, demo_ctx.bus, period)
    assert [s["rubrik"] for s in a["avsnitt"]] == RUBRIKER
    assert a["disclaimer"] == DISCLAIMER
    for s in a["avsnitt"]:
        assert s["block"], s["rubrik"]
        for b in s["block"]:          # varje block har innehåll eller säger uttryckligen att data saknas
            assert b.get("saknas") or b.get("text") or b.get("punkter") or b.get("rader"), (s["rubrik"], b)
    dump = json.dumps(a, ensure_ascii=False)
    for bad in (r"\bNaN\b", r"\bnan\b", r"\bNone\b", r"\binf\b", r"\bnull\b"):
        assert not re.search(bad, dump), bad
    moved = a["avsnitt"][0]["block"][0]
    assert any(r[0].startswith("Nasdaq 100") for r in moved["rader"])
    # inga påståenden om orsak för nyheter – bara "sammanföll med"
    assert "orsakades av" not in dump


def test_mag7_earnings_dates_in_demo(demo_ctx):
    ev = demo_ctx.store.get_events()
    kinds = set(ev["kind"])
    assert {f"RAPPORT {t}" for t in ("AAPL", "MSFT", "NVDA")} <= kinds


def test_daily_report_due_rules(demo_ctx):
    cfg, store = demo_ctx.config, demo_ctx.store
    with store.conn() as c:
        c.execute("DELETE FROM jobs WHERE name=?", (JOB,))
    tz = "Europe/Stockholm"
    tue_2130 = pd.Timestamp("2026-12-08 21:30", tz=tz)
    tue_2205 = pd.Timestamp("2026-12-08 22:05", tz=tz)
    sat_2300 = pd.Timestamp("2026-12-12 23:00", tz=tz)
    assert not daily_due(cfg, store, tue_2130)
    assert daily_due(cfg, store, tue_2205)
    assert not daily_due(cfg, store, sat_2300)
    # skickad 22:06 → inte due igen samma kväll, men nästa vardag efter 22:00
    with store.conn() as c:
        c.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)",
                  (JOB, pd.Timestamp("2026-12-08 22:06", tz=tz).tz_convert("UTC").isoformat()))
    assert not daily_due(cfg, store, pd.Timestamp("2026-12-08 23:50", tz=tz))
    assert not daily_due(cfg, store, pd.Timestamp("2026-12-09 21:59", tz=tz))
    assert daily_due(cfg, store, pd.Timestamp("2026-12-09 22:00", tz=tz))


def test_notify_text_under_limit(demo_ctx):
    a = build_market_analysis(demo_ctx.store, demo_ctx.universe, demo_ctx.bus, "dag")
    lines = notify_lines(a, "https://exempel.invalid/reports/dagsrapport.html")
    text = "\n".join(lines)
    assert len(text) < 3500
    assert DISCLAIMER in text and "reports/dagsrapport" in text
    big = {"notis": {"drivkrafter": ["x" * 900] * 3, "framat": ["y" * 900] * 3, "atgarder": ["z" * 900] * 50}}
    assert len("\n".join(notify_lines(big, "https://exempel.invalid/r.html"))) < 3500


def test_write_daily_report(demo_ctx):
    res = write_daily_report(demo_ctx, send=False)
    html = open(res["fil"], encoding="utf-8").read()
    # fokus först (NQ, ES, guld, silver, Mag7), sedan övrigt och var man läser mer
    order = ["Kort sagt", "Fokus: NQ, ES, guld, silver och Mag7", "Övrigt i marknaden", "Vill du läsa mer?"]
    pos = [html.find(r) for r in order]
    assert all(p >= 0 for p in pos) and pos == sorted(pos)
    assert "Vad rörde marknaden" in html and "analys_dag_" in html
    assert not re.search(r"\b(nan|NaN|inf|None)\b", re.sub(r"<[^>]+>", " ", html))
    assert DISCLAIMER in html
    full = open(res["analys"], encoding="utf-8").read()
    assert "Marknaden i stort" in full and "Så agerar vi" in full
    assert res["url"].endswith(".html") and "/reports/dagsrapport_" in res["url"]
    assert demo_ctx.store.kv_get("analys:dag")["period"] == "dag"


# ------------------------------------------------------------ del D: aktualitetsrankning
def test_relevance_scores_and_reasons(demo_ctx):
    from analysis.relevance import compute_relevance
    store, uni, bus = demo_ctx.store, demo_ctx.universe, demo_ctx.bus
    # en ticker med ny godkänd signal + volymlarm ska hamna överst
    t = uni.stocks()[0]
    bus.publish("05", "*", "signal.proposal", {"signals": [
        {"ticker": t, "strategi": "s3_fundamental", "tidsram": None, "status": "NY SIGNAL", "action": "KÖP"}],
        "s3_kandidater": [t]})
    bus.publish("01", "*", "risk.review", {"signalgranskning": [
        {"ticker": t, "strategi": "s3_fundamental", "tidsram": None, "beslut": "GODKÄND", "slutligt_forslag": "KÖP"}]})
    bus.publish("03", "00", "volume.alert", {"larm": [{"ticker": t, "typ": "dagsvolym", "ganger_normalt": 3.2}]})
    rel = compute_relevance(store, uni, bus)
    rows = rel["rankning"]
    assert all(0 <= r["poang"] <= 100 for r in rows)
    assert rows[0]["ticker"] == t
    assert "Signal" in rows[0]["skal"] and "Volym 3,2×" in rows[0]["skal"]
    assert all(r["skal"] for r in rows if r["poang"] > 0)
    assert all(not r["skal"] for r in rows if r["poang"] == 0)


def test_relevance_in_api_and_snapshot(demo_ctx):
    from terminal.server import Api
    AGENTS["03"](demo_ctx).run()
    api = Api(demo_ctx)
    r = api.relevance({})
    assert r["rankning"] and 0 <= r["rankning"][0]["poang"] <= 100
    from terminal.export import build_static
    static = build_static(demo_ctx)
    assert static["/api/relevance"]["rankning"]
