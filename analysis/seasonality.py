"""Säsongsmönster: historisk avkastning per kalendermånad, veckonummer, veckodag och OPEX-vecka.

Allt är HISTORIK – inte förutsägelser. Varje rad har antal observationer (n) och period.
Aktier har bara cirka 3 års historik i databasen, så n blir litet; det skrivs ut (n < 8 = för litet underlag).
Räntor (DGS10) mäts i procentenheter, övriga i procent.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import change, is_rate, returns, series_of
from data_sources.events import opex_dates

MIN_N = 8
MONTHS = ["jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]
WEEKDAYS = ["måndag", "tisdag", "onsdag", "torsdag", "fredag"]
HORIZON_DAYS = {"vecka": 7, "manad": 30, "kvartal": 91}
HORIZON_TEXT = {"vecka": "kommande vecka", "manad": "kommande månad", "kvartal": "kommande kvartal"}


def _stats(x: pd.Series) -> dict:
    x = x.dropna()
    n = int(len(x))
    if not n:
        return {"n": 0, "medel": None, "median": None, "andel_pos": None, "for_lite": True}
    return {"n": n, "medel": float(x.mean()), "median": float(x.median()),
            "andel_pos": float((x > 0).mean()), "for_lite": n < MIN_N}


def _period(s: pd.Series) -> str:
    return f"{s.index[0]:%Y-%m-%d} – {s.index[-1]:%Y-%m-%d}" if len(s) else "saknas"


def _grouped(r: pd.Series, keys, labels) -> list[dict]:
    out = []
    for k, lbl in labels:
        out.append({"nyckel": k, "namn": lbl, **_stats(r[keys == k])})
    return out


def seasonality(store, sym: str) -> dict:
    """Tabeller per månad, vecka, veckodag och OPEX-vecka mot övriga veckor."""
    s = series_of(store, sym)
    rate = is_rate(sym)
    res = {"ticker": sym, "ranta": rate, "period": _period(s), "dagar": int(len(s)),
           "manad": [], "vecka": [], "veckodag": [], "opex": []}
    if len(s) < 30:
        return res
    m = s.resample("ME").last().dropna()
    mr = returns(m, rate)
    res["manad"] = _grouped(mr, mr.index.month, [(i + 1, MONTHS[i]) for i in range(12)])
    w = s.resample("W-FRI").last().dropna()
    wr = returns(w, rate)
    weeks = wr.index.isocalendar().week.astype(int).to_numpy()
    res["vecka"] = [r for r in _grouped(wr, weeks, [(i, f"v{i}") for i in range(1, 54)]) if r["n"]]
    dr = returns(s, rate)
    res["veckodag"] = _grouped(dr, dr.index.dayofweek, list(enumerate(WEEKDAYS)))
    op = opex_dates(str(s.index[0].date()), months_ahead=0)["datum"]
    is_opex = wr.index.normalize().isin(pd.DatetimeIndex(op).normalize())   # veckan slutar på OPEX-fredagen
    res["opex"] = [{"nyckel": "opex", "namn": "OPEX-vecka", **_stats(wr[is_opex])},
                   {"nyckel": "ovriga", "namn": "Övriga veckor", **_stats(wr[~is_opex])}]
    return res


def seasonal_outlook(store, sym: str, horisont: str, today: pd.Timestamp | None = None) -> dict:
    """Historiskt utfall för samma kalenderperiod som börjar i dag (vecka/månad/kvartal) – alla tidigare år.

    För varje tidigare år: förändring från senaste stängning på eller före samma datum till
    senaste stängning på eller före datum + horisont. Historik, inte prognos."""
    if horisont not in HORIZON_DAYS:
        raise ValueError("horisont måste vara vecka, manad eller kvartal")
    s = series_of(store, sym)
    rate = is_rate(sym)
    today = pd.Timestamp(today if today is not None else pd.Timestamp.today())
    today = (today.tz_convert("Europe/Stockholm").tz_localize(None) if today.tzinfo else today).normalize()
    days = HORIZON_DAYS[horisont]
    out = {"ticker": sym, "horisont": horisont, "ranta": rate, "fran": f"{today:%d/%m}",
           "till": f"{today + pd.Timedelta(days=days):%d/%m}", "utfall": [], **_stats(pd.Series(dtype=float))}
    if len(s) < 30:
        out["period"] = "saknas"
        return out
    vals, years = [], []
    for y in range(s.index[0].year, today.year + 1):
        try:
            a_day = today.replace(year=y)
        except ValueError:                           # 29 februari
            a_day = today.replace(year=y, day=28)
        b_day = a_day + pd.Timedelta(days=days)
        if b_day >= today or a_day < s.index[0]:
            continue
        a, b = s[:a_day], s[:b_day]
        if a.empty or b.empty or b.index[-1] <= a.index[-1]:
            continue
        v = change(s, float(a.iloc[-1]), float(b.iloc[-1]), rate)
        if v is not None:
            vals.append(v)
            years.append(y)
    x = pd.Series(vals, index=years, dtype=float)
    out.update(_stats(x))
    out["utfall"] = [{"ar": int(y), "forandring": float(v)} for y, v in x.items()]
    out["period"] = f"{years[0]}–{years[-1]}" if years else "saknas"
    return out
