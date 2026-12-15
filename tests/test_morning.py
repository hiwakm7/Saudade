"""Morgonanalysen: när den skrivs, att alla avsnitt finns och att inga trasiga tal syns (demodata, offline)."""
import re

import pandas as pd
import pytest

from agents import AGENTS
from analysis.morning_report import build_morning, morning_due, write_morning_report
from core.base_agent import Context
from core.bus import MessageBus
from core.config import load_config
from core.storage import Storage
from main import PIPELINE

NAN = re.compile(r"\b(nan|NaN|inf|None)\b")


@pytest.fixture(scope="module")
def demo_ctx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("morgon")
    cfg = load_config(demo=True)
    cfg["general"]["db_path"] = str(tmp / "db" / "agents.db")
    cfg["general"]["reports_dir"] = str(tmp / "reports")
    store = Storage(cfg["general"]["db_path"])
    ctx = Context(cfg, store, MessageBus(store))
    for aid in PIPELINE:
        assert AGENTS[aid](ctx).run().ok
    return ctx


def test_due_only_weekday_mornings_once(tmp_path):
    cfg, st = load_config(demo=True), Storage(tmp_path / "t.db")
    tue = lambda h, m=0: pd.Timestamp(f"2026-12-15 {h:02d}:{m:02d}", tz="Europe/Stockholm").tz_convert("UTC")  # noqa: E731
    assert not morning_due(cfg, st, tue(8, 59))
    assert morning_due(cfg, st, tue(9, 7))
    assert not morning_due(cfg, st, tue(15, 30))                       # för sent för en morgonanalys
    assert not morning_due(cfg, st, pd.Timestamp("2026-12-19 09:00", tz="Europe/Stockholm"))   # lördag
    with st.conn() as c:
        c.execute("INSERT OR REPLACE INTO jobs VALUES (?,?)", ("morgonrapport", tue(9, 8).isoformat()))
    assert not morning_due(cfg, st, tue(10, 7))                         # redan skriven i dag


def test_build_has_all_sections_and_no_broken_numbers(demo_ctx):
    a = build_morning(demo_ctx)
    ids = [s["id"] for s in a["avsnitt"]]
    assert ids[0] == "kort" and ids[-1] == "mer"
    assert [i for i in ids if i in ("gardagen", "natten", "makro", "nyheter", "idag")] == \
        ["gardagen", "natten", "makro", "nyheter", "idag"]
    from analysis.reports import render_html
    html = render_html(a)
    assert not NAN.search(re.sub(r"<[^>]+>", " ", html))
    assert a["notis"] and "%" in " ".join(a["notis"])


def test_write_creates_file(demo_ctx):
    res = write_morning_report(demo_ctx, send=False)
    html = open(res["fil"], encoding="utf-8").read()
    assert "Morgonanalys" in html and "Vad kan vi förvänta i dag" in html and "Gårdagen på börsen" in html
