"""Prognos mot utfall: sparas, utvärderas mot stängningen, slutligt först när stängningen är satt,
träffsäkerheten jämförs med "alltid köp", och historiken använder ingen framtidsdata."""
import numpy as np
import pandas as pd

from analysis import forecast_check as fc
from core.storage import Storage


def _prices(st, sym, closes, start="2024-01-01"):
    idx = pd.bdate_range(start, periods=len(closes))
    c = np.asarray(closes, float)
    st.upsert_prices(sym, pd.DataFrame({"open": c, "high": c * 1.01, "low": c * 0.99, "close": c,
                                        "adj_close": c, "volume": 1e6}, index=idx))
    return idx


def _res(sym, lage, ref, up=None, dn=None):
    nv = ([{"namn": "topp", "pris": up, "sida": "ovanför"}] if up else []) + \
         ([{"namn": "botten", "pris": dn, "sida": "under"}] if dn else [])
    return {"ticker": sym, "namn": sym, "lage": lage, "poang": 3.0, "sakerhet": "medel", "senaste": ref, "nivaer": nv}


def test_record_and_evaluate_day(tmp_path):
    st = Storage(tmp_path / "t.db")
    idx = _prices(st, "NQ=F", [100.0] * 30 + [102.0])
    _prices(st, "ES=F", [100.0] * 30 + [99.0])
    day = idx[-1]
    morning = pd.Timestamp(f"{day:%Y-%m-%d} 08:07", tz="UTC")
    fc.record(st, [_res("NQ=F", "KÖPLÄGE", 100.0, up=101.5, dn=95), _res("ES=F", "KÖPLÄGE", 100.0)], "dag", morning)
    assert fc.trade_day(morning) == f"{day:%Y-%m-%d}"

    pre = fc.evaluate(st, "dag", f"{day:%Y-%m-%d}", pd.Timestamp(f"{day:%Y-%m-%d} 19:00", tz="UTC"))
    assert not pre["slutligt"]                                     # 14:00 i New York – inte stängt
    assert st.kv_get(f"prognos_utfall:dag:{day:%Y-%m-%d}") is None

    e = fc.evaluate(st, "dag", f"{day:%Y-%m-%d}", pd.Timestamp(f"{day:%Y-%m-%d} 23:30", tz="UTC"))
    assert e["slutligt"]
    r = {x["ticker"]: x for x in e["rader"]}
    assert r["NQ=F"]["traff"] is True and r["ES=F"]["traff"] is False
    assert r["NQ=F"]["upp_nadd"] is True and r["NQ=F"]["ned_nadd"] is False
    assert "1 av 2" in fc.summary_line(e)

    t = fc.track_record(st, "dag", pd.Timestamp(f"{day:%Y-%m-%d} 23:30", tz="UTC"))
    assert t["n_riktning"] == 2 and t["traff"] == 0.5 and t["alltid_kop"] == 0.5


def test_neutral_not_counted_as_hit(tmp_path):
    st = Storage(tmp_path / "t.db")
    idx = _prices(st, "GC=F", [100.0] * 100 + [100.1])
    d = f"{idx[-1]:%Y-%m-%d}"
    fc.record(st, [_res("GC=F", "NEUTRALT", 100.0)], "dag", pd.Timestamp(f"{d} 08:00", tz="UTC"))
    e = fc.evaluate(st, "dag", d, pd.Timestamp(f"{d} 23:30", tz="UTC"))
    assert e["rader"][0]["traff"] is None
    assert fc.stats([{**x, "datum": d} for x in e["rader"]])["n_riktning"] == 0


def test_week_waits_for_five_days(tmp_path):
    st = Storage(tmp_path / "t.db")
    idx = _prices(st, "SI=F", list(np.linspace(100, 110, 33)))
    start = idx[-3]                                                # bara tre dagar finns efter start
    fc.record(st, [_res("SI=F", "KÖPLÄGE", 100.0)], "vecka", pd.Timestamp(f"{start:%Y-%m-%d} 08:00", tz="UTC"))
    e = fc.evaluate(st, "vecka", f"{start:%Y-%m-%d}", pd.Timestamp("2030-01-01", tz="UTC"))
    assert not e["slutligt"] and e["rader"][0]["status"] == "preliminärt"


def test_previous_day_and_section(tmp_path):
    st = Storage(tmp_path / "t.db")
    idx = _prices(st, "NQ=F", [100.0] * 30 + [101.0, 102.0])
    for d in idx[-2:]:
        fc.record(st, [_res("NQ=F", "KÖPLÄGE", 100.0)], "dag", pd.Timestamp(f"{d:%Y-%m-%d} 08:00", tz="UTC"))
    assert fc.previous_day(st, "dag", f"{idx[-1]:%Y-%m-%d}") == f"{idx[-2]:%Y-%m-%d}"
    sec = fc.section(st, "dag", f"{idx[-2]:%Y-%m-%d}", "Gårdagens prognos mot utfall")
    assert sec and sec["block"][1]["rader"][0][4].startswith("✓")


def test_historical_check_uses_no_future(tmp_path):
    st = Storage(tmp_path / "t.db")
    rng = np.random.default_rng(1)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 900)))
    _prices(st, "NQ=F", closes, start="2020-01-01")
    a = fc.historical_check(st, ["NQ=F"], "dag", days=200)
    # ändra framtiden efter sista bedömningen: tidigare bedömningar får inte påverkas
    _prices(st, "NQ=F", np.r_[closes, closes[-1] * 1.5], start="2020-01-01")
    b = fc.historical_check(st, ["NQ=F"], "dag", days=201)
    ra = a["per_instrument"]["NQ=F"]
    assert ra["n_prognoser"] == 200 and a["totalt"]["alltid_kop"] is not None
    assert b["per_instrument"]["NQ=F"]["n_prognoser"] == 201
