"""Del B: omfattande analys + sammanfattning i demoläget (offline)."""
import json
import re

import pytest

from agents import AGENTS
from agents.agent_04_drift import PIPELINE
from analysis.daily_report import write_daily_report
from analysis.expected_range import expected_ranges
from analysis.market_data import focus_list
from analysis.market_story import DISCLAIMER
from analysis.reports import (_range_cells, _season_cell, build_comprehensive, build_summary, gather,
                              summary_notify_lines, write_reports)
from analysis.seasonality import seasonal_outlook
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage

OMFATTANDE = ["Köp- eller säljläge – kommande vecka", "Marknaden i stort", "Price action och nivåer", "Strategierna", "Säsongsmönster",
              "Reaktioner på makrohändelser och rapporter", "Historiska rörelser och analogier", "Makroekonomi",
              "Jämförelser och korrelationer", "Så agerar vi", "Mest aktuella"]
NAN = re.compile(r"\b(nan|NaN|inf|None)\b")


@pytest.fixture(scope="module")
def demo_ctx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("rapporter")
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp / "reports")
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    return ctx


@pytest.fixture(scope="module")
def base(demo_ctx):
    return gather(demo_ctx.store, demo_ctx.config)


def _text_of(a: dict) -> str:
    """All text i rapporten utom bilddata."""
    out = []
    for s in a["avsnitt"]:
        out.append(s["rubrik"])
        for b in s["block"]:
            if b["typ"] != "bild":
                out.append(json.dumps(b, ensure_ascii=False))
    return "\n".join(out)


def _strip_img(h: str) -> str:
    return re.sub(r"data:image/png;base64,[A-Za-z0-9+/=]+", "", h)


@pytest.mark.parametrize("period", ["dag", "vecka"])
def test_comprehensive_has_all_sections_in_order_without_nan(demo_ctx, base, period):
    a = build_comprehensive(demo_ctx, period, base=base)
    # veckan har dessutom prognos mot utfall (förra veckans läge, dagsprognoserna, prisdelen bakåt i tiden)
    assert [s["rubrik"] for s in a["avsnitt"] if not s["id"].startswith("prognos")] == OMFATTANDE
    if period == "vecka":
        assert any(s["id"].startswith("prognos_historik") for s in a["avsnitt"])
    assert all(s["block"] for s in a["avsnitt"])
    assert not NAN.search(_text_of(a))
    imgs = [b for s in a["avsnitt"] for b in s["block"] if b["typ"] == "bild"]
    assert len(imgs) >= 8 and all(b["data"].startswith("data:image/png;base64,") for b in imgs)


def test_summary_only_week_month_quarter(demo_ctx, base):
    s = build_summary(demo_ctx.store, demo_ctx.config, base=base)
    # först köp-/säljläget, sedan de tre horisonterna
    assert [x["id"] for x in s["avsnitt"]] == ["lage", "vecka", "manad", "kvartal"]
    assert [x["rubrik"] for x in s["avsnitt"][1:]] == ["Kommande vecka", "Kommande månad", "Kommande kvartal"]
    for sec in s["avsnitt"][1:]:
        typer = [b["typ"] for b in sec["block"]]
        assert typer == ["text", "tabell", "lista", "lista"]
        tab = sec["block"][1]
        assert [r[0] for r in tab["rader"]] == [base["data"][t]["namn"] for t in focus_list(demo_ctx.config)]
        assert [b["rubrik"] for b in sec["block"][2:]] == ["Schemalagda händelser", "Vad skulle ändra bilden"]
    assert not NAN.search(_text_of(s))
    assert not any(b["typ"] == "bild" for x in s["avsnitt"] for b in x["block"])


def test_summary_numbers_come_from_part_a(demo_ctx, base):
    s = build_summary(demo_ctx.store, demo_ctx.config, base=base)
    store, now = demo_ctx.store, base["now"]
    for sec in s["avsnitt"][1:]:
        h = sec["id"]
        rows = {r[0]: r for r in sec["block"][1]["rader"]}
        for sym, nm in (("NQ=F", "NQ"), ("GC=F", "Guld"), ("DGS10", "USA 10 år")):
            rate = sym == "DGS10"
            r = expected_ranges(store, sym, 60)[h]
            assert (rows[nm][2], rows[nm][3]) == _range_cells(r, rate)
            assert rows[nm][4] == _season_cell(seasonal_outlook(store, sym, h, today=now), rate, compact=True)
    # instrument utan data skrivs ut som saknas, aldrig som tal
    missing = [t for t in focus_list(demo_ctx.config) if base["data"][t].get("saknas")]
    for t in missing:
        row = next(r for r in s["avsnitt"][1]["block"][1]["rader"] if r[0] == base["data"][t]["namn"])
        assert row[2] == "saknas"


def test_small_sample_is_flagged(demo_ctx, base):
    # AAPL har bara tre års data i demot → säsongen markeras som för litet underlag
    so = base["data"]["AAPL"]["sasong"]["manad"]
    assert so["n"] < 8 and so["for_lite"]
    assert _season_cell(so, False, compact=True).endswith("⚠")
    assert "för litet underlag" in _season_cell(so, False)


def test_write_reports_files_notification_and_terminal(demo_ctx):
    res = write_reports(demo_ctx, "dag")
    full, summ = open(res["analys"], encoding="utf-8").read(), open(res["sammanfattning"], encoding="utf-8").read()
    assert re.search(r"analys_dag_\d{4}-\d{2}-\d{2}\.html$", res["analys"])
    assert re.search(r"sammanfattning_\d{4}-\d{2}-\d{2}\.html$", res["sammanfattning"])
    for h in (full, summ):
        assert DISCLAIMER in h and not NAN.search(_strip_img(h))
    for r in OMFATTANDE:
        assert f">{r}</a>" in full                  # innehållsförteckning med ankarlänkar
    assert 'href="#priceaction"' in full and 'id="priceaction"' in full
    assert "<img" not in summ and "Kommande kvartal" in summ
    # notisen: nyckelpunkter + länkar till båda filerna, under 3 500 tecken
    text = "\n".join(res["notis"])
    assert len(text) < 3500 and DISCLAIMER in text
    assert res["urls"]["analys"] in text and res["urls"]["sammanfattning"] in text
    assert "Kommande vecka" in text and "Kommande kvartal" in text
    # terminalen: sammanfattningen direkt + knapp till den omfattande analysen
    from terminal.export import build_static
    from terminal.server import Api
    api = Api(demo_ctx).analyses({})
    assert [x["id"] for x in api["sammanfattning"]["avsnitt"][:2]] == ["lage", "vecka"]
    assert api["filer"]["analys"].startswith("analys_dag_")
    st = build_static(demo_ctx)["/api/analyses"]
    assert st["filer"]["sammanfattning"].startswith("sammanfattning_")


def test_notify_lines_respect_limit(demo_ctx, base):
    s = build_summary(demo_ctx.store, demo_ctx.config, base=base)
    lines = summary_notify_lines(s, {"analys": "https://x/a.html", "sammanfattning": "https://x/s.html"}, limit=600)
    assert len("\n".join(lines)) <= 600 and lines[-1] == DISCLAIMER and "https://x/a.html" in "\n".join(lines)


def test_daily_and_weekly_write_both_versions(demo_ctx):
    res = write_daily_report(demo_ctx, send=False)
    assert res["analys"].endswith(".html") and "analys_dag_" in res["analys"]
    assert "sammanfattning_" in res["sammanfattning"] and res["tecken_notis"] < 3500
    w = AGENTS["06"](demo_ctx).step(send=False)
    assert "analys_vecka_" in w["analys"] and "sammanfattning_" in w["sammanfattning"]
    names = {p.name for p in demo_ctx.reports_dir.glob("*.html")}
    assert any(n.startswith("analys_vecka_") for n in names) and any(n.startswith("analys_dag_") for n in names)
