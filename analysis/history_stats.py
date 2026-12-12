"""Historisk statistik: fördelningar, percentiler, volatilitetsregim, nedgångar och analogier.

Allt beskriver vad som HAR hänt (med n och period) – inget är en prognos.
Kurser i procent, räntor (DGS10) i procentenheter.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from analysis.market_data import change, is_rate, returns, series_of

MIN_N = 8
HORIZON_DAYS = {"vecka": 5, "manad": 21, "kvartal": 63}     # handelsdagar
RESAMPLE = {"vecka": "W-FRI", "manad": "ME", "kvartal": "QE"}
TRADING_DAYS = 252


def _pct_rank(x: pd.Series, v: float) -> float | None:
    x = x.dropna()
    return float((x < v).mean() * 100) if len(x) and v is not None and np.isfinite(v) else None


def distribution(s: pd.Series, horisont: str, rate: bool) -> dict:
    """Fördelning av icke-överlappande perioders avkastning + var nuvarande rörelse ligger."""
    out = {"horisont": horisont, "n": 0, "for_lite": True}
    if len(s) < 30:
        return out
    per = returns(s.resample(RESAMPLE[horisont]).last().dropna(), rate)
    h = HORIZON_DAYS[horisont]
    now = change(s, float(s.iloc[-1 - h]), float(s.iloc[-1]), rate) if len(s) > h else None
    q = per.quantile([0.05, 0.25, 0.5, 0.75, 0.95]) if len(per) else pd.Series(dtype=float)
    out.update({"n": int(len(per)), "for_lite": len(per) < MIN_N,
                "period": f"{per.index[0]:%Y-%m} – {per.index[-1]:%Y-%m}" if len(per) else "saknas",
                "p05": float(q.loc[0.05]) if len(q) else None, "p25": float(q.loc[0.25]) if len(q) else None,
                "median": float(q.loc[0.5]) if len(q) else None, "p75": float(q.loc[0.75]) if len(q) else None,
                "p95": float(q.loc[0.95]) if len(q) else None, "andel_pos": float((per > 0).mean()) if len(per) else None,
                "nu": now, "nu_percentil": _pct_rank(per, now), "_varden": per})
    return out


def vol_regime(s: pd.Series, rate: bool, window: int = 20) -> dict:
    r = returns(s, rate)
    if len(r) < window + 20:
        return {"n": 0, "for_lite": True}
    rv = r.rolling(window).std().dropna() * np.sqrt(TRADING_DAYS)
    now = float(rv.iloc[-1])
    pct = _pct_rank(rv, now)
    regim = "låg" if pct is not None and pct < 25 else "hög" if pct is not None and pct > 75 else "normal"
    return {"fonster_dagar": window, "nu": now, "percentil": pct, "median": float(rv.median()), "regim": regim,
            "n": int(len(rv)), "for_lite": False, "period": f"{rv.index[0]:%Y-%m-%d} – {rv.index[-1]:%Y-%m-%d}"}


def drawdowns(s: pd.Series, rate: bool) -> dict:
    if len(s) < 2:
        return {}
    if rate:                       # för räntor: största fall i procentenheter från högsta nivå
        dd = s - s.cummax()
    else:
        dd = s / s.cummax() - 1
    i = dd.idxmin()
    return {"max": float(dd.min()), "max_datum": f"{i:%Y-%m-%d}",
            "topp_datum": f"{s[:i].idxmax():%Y-%m-%d}", "nu": float(dd.iloc[-1])}


def features(s: pd.Series, rate: bool) -> pd.DataFrame:
    """Trend 20/60 dagar, volatilitet 20 dagar och avstånd till SMA200 för varje dag."""
    r = returns(s, rate)
    f = pd.DataFrame({
        "trend20": (s - s.shift(20)) if rate else s / s.shift(20) - 1,
        "trend60": (s - s.shift(60)) if rate else s / s.shift(60) - 1,
        "vol20": r.rolling(20).std() * np.sqrt(TRADING_DAYS),
        "sma200": (s - s.rolling(200).mean()) if rate else s / s.rolling(200).mean() - 1,
    })
    return f.dropna()


def analogs(s: pd.Series, rate: bool, k: int = 5, gap_days: int = 60) -> dict:
    """De k historiska dagarna som mest liknar nuläget (standardiserat avstånd) och vad som hände efter."""
    f = features(s, rate)
    if len(f) < 300:
        return {"analogier": [], "n_kandidater": int(len(f)), "for_lite": True}
    cur = f.iloc[-1]
    hist = f.iloc[:-63]                          # utfall efter 1 kvartal måste vara känt
    z = (hist - f.mean()) / f.std()
    zc = (cur - f.mean()) / f.std()
    dist = np.sqrt(((z - zc) ** 2).sum(axis=1)).sort_values()
    chosen: list[pd.Timestamp] = []
    for d in dist.index:
        if all(abs((d - c).days) > gap_days for c in chosen):
            chosen.append(d)
        if len(chosen) == k:
            break
    pos = {d: s.index.get_loc(d) for d in chosen}
    rows = []
    for d in chosen:
        i = pos[d]
        v = float(s.iloc[i])
        after = {name: (change(s, v, float(s.iloc[i + h]), rate) if i + h < len(s) else None)
                 for name, h in HORIZON_DAYS.items()}
        rows.append({"datum": f"{d:%Y-%m-%d}", "avstand": float(dist[d]),
                     **{c: float(hist.loc[d, c]) for c in f.columns}, **{f"efter_{k_}": v_ for k_, v_ in after.items()}})
    summ = {}
    for name in HORIZON_DAYS:
        x = pd.Series([r[f"efter_{name}"] for r in rows], dtype=float).dropna()
        summ[name] = {"n": int(len(x)), "median": float(x.median()) if len(x) else None,
                      "upp": int((x > 0).sum())}
    return {"nu": {c: float(cur[c]) for c in f.columns}, "analogier": rows, "efter": summ,
            "n_kandidater": int(len(hist)), "for_lite": False,
            "period": f"{hist.index[0]:%Y-%m-%d} – {hist.index[-1]:%Y-%m-%d}"}


def history_stats(store, sym: str) -> dict:
    s = series_of(store, sym)
    rate = is_rate(sym)
    return {"ticker": sym, "ranta": rate, "dagar": int(len(s)),
            "period": f"{s.index[0]:%Y-%m-%d} – {s.index[-1]:%Y-%m-%d}" if len(s) else "saknas",
            "fordelning": {h: distribution(s, h, rate) for h in HORIZON_DAYS},
            "volatilitet": vol_regime(s, rate), "nedgang": drawdowns(s, rate), "analogier": analogs(s, rate)}
